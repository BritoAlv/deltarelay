package server

import (
	"encoding/json"
	"math"
	"net/http"
	"testing"
	"time"

	"deltarelay/internal/protocol"
)

func TestHostCPUUsesAggregateCounterDeltas(t *testing.T) {
	const online = "\ncpu0 50 0 10 100 0 0 0 0\ncpu3 80 0 20 200 0 0 0 0\nintr 27\n"
	before := parseHostCPU("cpu  500 10 100 1000 50 5 10 20 100 2" + online)
	after := parseHostCPU("cpu  520 15 110 1050 60 8 12 30 110 4" + online)
	if after.logicalCPUs != 2 {
		t.Fatalf("logical CPUs = %d, want 2 online CPUs", after.logicalCPUs)
	}
	elapsed := 15*time.Second + 400*time.Millisecond
	got := after.usageSince(before, elapsed)
	// 40 ticks of work out of 110 total, including idle, I/O wait and steal.
	// The guest columns add no extra time beyond what's in user and nice.
	if got == nil || got.WindowMS != 15400 || math.Abs(got.Percent-100*40.0/110) > 1e-9 {
		t.Fatalf("unexpected host CPU sample: %+v", got)
	}

	idle := after
	idle.ticks[cpuIdle] += 50
	if got := idle.usageSince(after, elapsed); got == nil || got.Percent != 0 {
		t.Fatalf("fully idle interval should report an observed zero: %+v", got)
	}

	reset := after
	reset.ticks[cpuIOWait] = before.ticks[cpuIOWait] - 1
	hotplug := after
	hotplug.logicalCPUs++
	if after.usageSince(hostCPUCounters{}, elapsed) != nil ||
		reset.usageSince(before, elapsed) != nil ||
		hotplug.usageSince(before, elapsed) != nil ||
		after.usageSince(after, elapsed) != nil {
		t.Fatal("CPU usage requires two comparable samples with advancing counters")
	}
}

func TestHostMemoryUsesAvailableRatherThanFree(t *testing.T) {
	memory := parseHostMemory("MemTotal: 8388608 kB\nMemFree: 1024 kB\nMemAvailable: 5242880 kB\n")
	if memory == nil || memory.TotalBytes != 8<<30 || memory.AvailableBytes != 5<<30 {
		t.Fatalf("unexpected host memory: %+v", memory)
	}
	if memory := parseHostMemory("MemAvailable: 0 kB\nMemTotal: 1024 kB\n"); memory == nil || memory.AvailableBytes != 0 {
		t.Fatalf("zero available memory should be reported: %+v", memory)
	}
	for _, invalid := range []string{
		"MemTotal: 1024 kB\nMemFree: 512 kB\n",
		"MemTotal: 1024 kB\nMemAvailable: 2048 kB\n",
		"MemTotal: 18014398509481984 kB\nMemAvailable: 1024 kB\n",
	} {
		if memory := parseHostMemory(invalid); memory != nil {
			t.Fatalf("invalid memory should be omitted: %+v", memory)
		}
	}
}

func TestInfoMarksOldHostSamplesStale(t *testing.T) {
	h, _ := testServer(t)
	host := &protocol.HostUsage{SampledAt: time.Now().Add(-3 * resourceSampleInterval), LogicalCPUs: 2}
	h.resources.Store(&resourceUsage{host: host})
	w := relayRequest(t, h, http.MethodGet, "/info", nil, "")
	var info protocol.Info
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &info) != nil {
		t.Fatalf("info failed: %d %s", w.Code, w.Body)
	}
	if info.HostUsage == nil || !info.HostUsage.Stale || info.HostUsage.CPU != nil ||
		!info.HostUsage.SampledAt.Equal(host.SampledAt) || host.Stale {
		t.Fatalf("staleness was not returned separately from the immutable sample: %+v", info.HostUsage)
	}
}
