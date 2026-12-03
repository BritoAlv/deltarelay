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

const resourceSampleInterval = 15 * time.Second

type resourceUsage struct {
	process protocol.ProcessUsage
	host    *protocol.HostUsage
}

// Sample independently of /info traffic so each consumer sees the same recent
// reading and health checks never need to wait for a CPU measurement.
func (s *Server) startResourceSampling(parent context.Context) {
	ctx, cancel := context.WithCancel(parent)
	s.stopSampling = cancel

	var previousAt time.Time
	var previousProcessCPU time.Duration
	var previousProcessOK bool
	var previousHostCPU hostCPUCounters
	sample := func() {
		now := time.Now()
		elapsed := now.Sub(previousAt)
		processCPU, ok := processCPUTime()
		hostCPU := readHostCPU()
		memory := readHostMemory()
		usage := &resourceUsage{process: protocol.ProcessUsage{RSSBytes: processRSS()}}
		if ok && previousProcessOK && elapsed > 0 && processCPU >= previousProcessCPU {
			percent := 100 * float64(processCPU-previousProcessCPU) / float64(elapsed)
			usage.process.CPUPercent = &percent
		}
		if hostCPU.logicalCPUs > 0 || memory != nil {
			usage.host = &protocol.HostUsage{
				SampledAt: now, LogicalCPUs: hostCPU.logicalCPUs,
				CPU: hostCPU.usageSince(previousHostCPU, elapsed), Memory: memory,
			}
		}
		s.resources.Store(usage)
		previousAt, previousProcessCPU, previousProcessOK, previousHostCPU = now, processCPU, ok, hostCPU
	}

	sample()
	go func() {
		ticker := time.NewTicker(resourceSampleInterval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				sample()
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
