package server

import (
	"math"
	"os"
	"strconv"
	"strings"
	"time"

	"deltarelay/internal/protocol"
)

const (
	cpuIdle   = 3
	cpuIOWait = 4
	cpuSteal  = 7
)

type hostCPUCounters struct {
	ticks       [8]uint64
	logicalCPUs int
}

func readHostCPU() hostCPUCounters {
	data, err := os.ReadFile("/proc/stat")
	if err != nil {
		return hostCPUCounters{}
	}
	return parseHostCPU(string(data))
}

func parseHostCPU(data string) hostCPUCounters {
	line, rest, _ := strings.Cut(data, "\n")
	fields := strings.Fields(line)
	var cpu hostCPUCounters
	if len(fields) < 1+len(cpu.ticks) || fields[0] != "cpu" {
		return hostCPUCounters{}
	}
	// Guest and guest_nice are already included in user and nice time.
	for mode := range cpu.ticks {
		ticks, err := strconv.ParseUint(fields[mode+1], 10, 64)
		if err != nil {
			return hostCPUCounters{}
		}
		cpu.ticks[mode] = ticks
	}
	// The aggregate "cpu" line is followed by one "cpuN" line per online CPU.
	for row := range strings.Lines(rest) {
		if len(row) < 4 || !strings.HasPrefix(row, "cpu") || row[3] < '0' || row[3] > '9' {
			break
		}
		cpu.logicalCPUs++
	}
	return cpu
}

func (cpu hostCPUCounters) usageSince(previous hostCPUCounters, elapsed time.Duration) *protocol.HostCPUUsage {
	window := elapsed.Milliseconds()
	if cpu.logicalCPUs == 0 || cpu.logicalCPUs != previous.logicalCPUs || window <= 0 {
		return nil
	}
	var busy, total float64
	for mode, ticks := range cpu.ticks {
		if ticks < previous.ticks[mode] {
			// Counters can reset, and Linux iowait is not always monotonic.
			return nil
		}
		delta := float64(ticks - previous.ticks[mode])
		total += delta
		if mode != cpuIdle && mode != cpuIOWait && mode != cpuSteal {
			busy += delta
		}
	}
	if total == 0 {
		return nil
	}
	return &protocol.HostCPUUsage{Percent: 100 * (busy / total), WindowMS: window}
}

func readHostMemory() *protocol.HostMemoryUsage {
	data, err := os.ReadFile("/proc/meminfo")
	if err != nil {
		return nil
	}
	return parseHostMemory(string(data))
}

func parseHostMemory(data string) *protocol.HostMemoryUsage {
	var memory protocol.HostMemoryUsage
	availableFound := false
	for line := range strings.Lines(data) {
		name, value, _ := strings.Cut(line, ":")
		if name != "MemTotal" && name != "MemAvailable" {
			continue
		}
		fields := strings.Fields(value)
		if len(fields) != 2 || fields[1] != "kB" {
			return nil
		}
		kib, err := strconv.ParseUint(fields[0], 10, 64)
		if err != nil || kib > math.MaxUint64/1024 {
			return nil
		}
		if name == "MemTotal" {
			memory.TotalBytes = kib * 1024
		} else {
			memory.AvailableBytes = kib * 1024
			availableFound = true
		}
		if memory.TotalBytes > 0 && availableFound {
			break
		}
	}
	if memory.TotalBytes == 0 || !availableFound || memory.AvailableBytes > memory.TotalBytes {
		return nil
	}
	return &memory
}
