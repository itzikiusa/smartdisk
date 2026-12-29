# Hidden SmartDisk app comparison

Run on a logged-in Mac from the repository root after building both local app bundles. Use an unsandboxed terminal so LaunchServices passes the volatile preference overrides. Leave both SmartDisk apps closed throughout.

```sh
xcrun swift bench/gui/probe.swift --run
```

Six paired rounds alternate Blood first and Rust first. Use `--rounds 1` for a smoke run or `--developer-id` for the builds under `.build/developer-id`. The default location is `.build`. The script emits one JSON object to stdout after all rounds succeed.

- `sizes` counts logical file bytes for each entire bundle, the UI executable and the volume helper. Both executables are already in the bundle total.
- `startup_ms` spans the launch request through the first observed `isFinishedLaunching` result, with approximately 4 ms polling. It includes LaunchServices overhead. `startup_cpu_ms` counts UI process CPU time through that observation.
- After one hidden settling second, `idle_cpu_ms` measures CPU time over `idle_window_ms` (about another second). `idle_rss_bytes` is the UI process’s resident size at the end. CPU time sums user and system Mach ticks from [Apple’s task counters](https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/kern/bsd_kern.c#L1055-L1063), converted with the machine timebase. No helper workloads or cache purges are part of this probe.

The probe requests hidden launches without activation or recent items. Launch arguments suppress window restoration and mask saved volumes and extension choices for each process. It refuses existing apps, verifies the new process identity before quitting, and uses normal quit only. A launch timeout (15 seconds), visibility change or failed quit (8 seconds) stops the run. If identity cannot be confirmed or a launch completes late, check for a hidden SmartDisk instance before retrying.
