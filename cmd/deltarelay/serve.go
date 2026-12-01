package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"syscall"
	"time"

	"deltarelay/internal/fsx"
	"deltarelay/internal/mailbox"
	"deltarelay/internal/protocol"
	"deltarelay/internal/server"
	"deltarelay/internal/store"
	"deltarelay/internal/upstream"
)

const nearbyRelayPorts = 8

type relayListenerRecord struct {
	Port int `json:"port"`
	PID  int `json:"pid"`
}

func serve(ctx context.Context, args []string, stderr io.Writer) error {
	flags := flag.NewFlagSet("serve", flag.ContinueOnError)
	flags.SetOutput(stderr)
	listen := flags.String("listen", defaultServeListen, "listen address; loopback is safe for an SSH tunnel")
	autoPort := flags.Bool("auto-port", false, "select and save a free loopback port on first start (for SSH setup)")
	directory := flags.String("data", defaultDataDirectory, "private persistent cache directory")
	maxBody := flags.Int64("max-body-bytes", protocol.DefaultMaxBodySize, "maximum reconstructed body size")
	concurrent := flags.Int("concurrency", server.DefaultMaxConcurrent, "maximum concurrent authenticated requests")
	cert := flags.String("tls-cert", "", "TLS certificate PEM (requires --tls-key)")
	key := flags.String("tls-key", "", "TLS private-key PEM")
	rulesFile := flags.String("upstreams", "", "JSON upstream allowlist; omission disables forwarding")
	allowPrivate := flags.Bool("allow-private-upstreams", false, "permit HTTP/private upstreams for local tests only")
	maxCache := flags.Int64("max-cache-bytes", defaultCacheBytes, "persistent chunk/body cache limit; no automatic eviction")
	maxJournal := flags.Int("max-journal-records", server.DefaultMaxJournalRecords, "maximum durable provider request claims")
	headerTimeout := flags.Duration("header-timeout", server.DefaultHeaderTimeout, "provider response-header timeout")
	idleTimeout := flags.Duration("idle-timeout", server.DefaultIdleTimeout, "maximum gap between provider response bytes")
	tokenFile := flags.String("token-file", "", "private relay token file; otherwise DELTARELAY_TOKEN")
	retention := flags.Duration("response-retention", mailbox.DefaultRetention, "retain unacknowledged payloads after completion; tombstones are never evicted")
	maxResponse := flags.Int64("max-response-bytes", mailbox.DefaultResponseBytes, "maximum raw provider response per request")
	maxResponseStorage := flags.Int64("max-response-storage-bytes", mailbox.DefaultStorageBytes, "maximum aggregate checksummed response payload storage")
	maxRuntime := flags.Duration("max-runtime", server.DefaultMaxRuntime, "maximum provider job lifetime, including while PC is offline")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if flags.NArg() != 0 || (*cert == "") != (*key == "") {
		return errors.New("unexpected arguments or incomplete TLS certificate/key pair")
	}
	var preferredPort int
	if *autoPort {
		host, port, err := net.SplitHostPort(*listen)
		preferredPort, _ = strconv.Atoi(port)
		if err != nil || host != "127.0.0.1" || preferredPort < 1024 || preferredPort > 65535 {
			return errors.New("--auto-port requires --listen 127.0.0.1:PORT with a port from 1024 to 65535")
		}
	}
	// CLI flags are always explicit values, unlike constructor zero values that
	// select a documented default. Keep early errors for invalid limits.
	if *maxBody < 1 || *maxBody > protocol.DefaultMaxBodySize || *concurrent < 1 || *concurrent > 64 || *maxCache < 1 || *maxJournal < 1 || *headerTimeout <= 0 || *idleTimeout <= 0 || *retention < mailbox.MinRetention || *maxResponse < 1 || *maxResponseStorage < mailbox.MinStorageBytes || *maxRuntime <= 0 {
		return errors.New("invalid body size or concurrency limit")
	}
	token, err := readToken(*tokenFile, "DELTARELAY_TOKEN")
	if err != nil {
		return err
	}
	rules, err := upstream.Load(*rulesFile)
	if err != nil {
		return err
	}
	storage, err := store.OpenLimited(*directory, *maxCache)
	if err != nil {
		return err
	}
	lock, err := os.OpenFile(filepath.Join(storage.Directory(), ".server.lock"), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return errors.New("data directory is already owned by another server")
	}
	handler, err := server.New(server.Config{Store: storage, Token: token, MaxBodySize: *maxBody, MaxConcurrent: *concurrent,
		Upstreams: rules, AllowPrivateUpstreams: *allowPrivate, HeaderTimeout: *headerTimeout, IdleTimeout: *idleTimeout, MaxJournalRecords: *maxJournal,
		Context: ctx, ResponseRetention: *retention, MaxResponseBytes: *maxResponse, MaxResponseStorageBytes: *maxResponseStorage, MaxRuntime: *maxRuntime})
	if err != nil {
		return err
	}
	defer handler.Close()
	address := *listen
	// Match net/http's default service port for an explicitly empty address.
	if address == "" {
		address = ":http"
		if *cert != "" {
			address = ":https"
		}
	}
	listener, err := listenForRelay(address, storage.Directory(), preferredPort)
	if err != nil {
		return err
	}
	defer listener.Close()
	srv := &http.Server{
		Addr: listener.Addr().String(), Handler: handler, ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout: 2 * time.Minute, MaxHeaderBytes: 16 << 10,
		BaseContext: func(net.Listener) context.Context { return ctx },
	}
	fmt.Fprintf(stderr, "deltarelay listening on %s (persistent store: %s)\n", srv.Addr, *directory)
	return runHTTPServer(ctx, srv, 10*time.Second, func() error {
		if *cert != "" {
			return srv.ServeTLS(listener, *cert, *key)
		}
		return srv.Serve(listener)
	})
}

// Called under the data directory lock. Publish the actual bound port without
// releasing the socket, and reuse it so recovery keeps the same tunnel target.
func listenForRelay(address, directory string, preferredPort int) (net.Listener, error) {
	if preferredPort == 0 {
		return net.Listen("tcp", address)
	}
	path := filepath.Join(directory, ".listener.json")
	record, err := readRelayListenerRecord(path)
	var listener net.Listener
	switch {
	case errors.Is(err, os.ErrNotExist):
		listener, err = listenNearby(preferredPort)
	case err == nil:
		listener, err = net.Listen("tcp4", "127.0.0.1:"+strconv.Itoa(record.Port))
		if errors.Is(err, syscall.EADDRINUSE) {
			return nil, fmt.Errorf("assigned relay port %d is already in use: %w", record.Port, err)
		}
	default:
		return nil, err
	}
	if err != nil {
		return nil, err
	}
	record = relayListenerRecord{Port: listener.Addr().(*net.TCPAddr).Port, PID: os.Getpid()}
	if err := fsx.WriteJSON(path, record); err != nil {
		listener.Close()
		return nil, err
	}
	return listener, nil
}

func readRelayListenerRecord(path string) (relayListenerRecord, error) {
	var record relayListenerRecord
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return record, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return record, err
	}
	if !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 4096 {
		return record, errors.New("invalid private relay listener record")
	}
	data, err := io.ReadAll(io.LimitReader(file, 4097))
	if err != nil {
		return record, err
	}
	if json.Unmarshal(data, &record) != nil || record.Port < 1024 || record.Port > 65535 || record.PID <= 1 {
		return record, errors.New("invalid relay listener record")
	}
	return record, nil
}

func listenNearby(preferredPort int) (net.Listener, error) {
	step := 1
	if preferredPort+nearbyRelayPorts > 65535 {
		step = -1
	}
	for offset := 0; offset <= nearbyRelayPorts; offset++ {
		port := preferredPort + step*offset
		listener, err := net.Listen("tcp4", "127.0.0.1:"+strconv.Itoa(port))
		if err == nil || !errors.Is(err, syscall.EADDRINUSE) {
			return listener, err
		}
	}
	return net.Listen("tcp4", "127.0.0.1:0")
}
