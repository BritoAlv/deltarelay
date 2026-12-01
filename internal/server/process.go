package server

import (
	"context"
	"math"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"

	"deltarelay/internal/protocol"
)

const processSampleInterval = 15 * time.Second

// Sample independently of /info traffic so each consumer sees the same recent
// reading and health checks never need to wait for a CPU measurement.
func (s *Server) startProcessSampling(parent context.Context) {
	ctx, cancel := context.WithCancel(parent)
	s.stopSampling = cancel
	s.processUsage.Store(&protocol.ProcessUsage{RSSBytes: processRSS()})

	go func() {
		previousAt := time.Now()
		previousCPU, previousOK := processCPUTime()
		ticker := time.NewTicker(processSampleInterval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				now := time.Now()
				cpu, ok := processCPUTime()
				usage := &protocol.ProcessUsage{RSSBytes: processRSS()}
				if elapsed := now.Sub(previousAt); ok && previousOK && elapsed > 0 && cpu >= previousCPU {
					percent := 100 * float64(cpu-previousCPU) / float64(elapsed)
					usage.CPUPercent = &percent
				}
				s.processUsage.Store(usage)
				previousAt, previousCPU, previousOK = now, cpu, ok
			}
		}
	}()
}

func processCPUTime() (time.Duration, bool) {
	var usage syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &usage); err != nil {
		return 0, false
	}
	return time.Duration(usage.Utime.Nano() + usage.Stime.Nano()), true
}

func processRSS() *uint64 {
	// Linux statm reports resident pages in its second field. Do not use
	// rusage.Maxrss here, which is a high-water mark rather than current RAM.
	data, err := os.ReadFile("/proc/self/statm")
	if err != nil {
		return nil
	}
	fields := strings.Fields(string(data))
	if len(fields) < 2 {
		return nil
	}
	pages, err := strconv.ParseUint(fields[1], 10, 64)
	pageSize := uint64(os.Getpagesize())
	if err != nil || pages > math.MaxUint64/pageSize {
		return nil
	}
	resident := pages * pageSize
	return &resident
}
