# README dashboard captures

These PNGs are cropped captures of the DeltaRelay dashboard. The savings capture
shows retained measurements from November 12, 2026 (local time). The architecture
capture uses an example supervisor topology.

- `dashboard-savings.png`: Overview upload-composition and cache-reuse panels,
  with the **Last 7 days** range selected. Values are rounded by the dashboard.
  Automatic refresh was paused for the capture. The chart reports finished
  requests only and retains its failed/cancelled counts. Cache reuse and
  encoded-upload reduction are different measurements.
- `dashboard-architecture.png`: the read-only **Architecture** view under System
  controls, including its legend and the OpenChamber / Varro in VS Code
  health gate. The remote computer contains the relay, request chunk cache, and
  response mailbox. The capture shows request, response, and management paths.

Only aggregate traffic and component labels are included—no prompts, session
identifiers, host addresses, credentials, or account metadata. These are fixed
snapshots, not live status or guarantees of savings or connectivity. When
replacing them, update the README figures and captions to match the new capture.
