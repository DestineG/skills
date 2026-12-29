# Personal Antigravity Skills

Personal agent skills repository, where each skill lives in its own directory with independent `uv` / `pyproject.toml` dependency management.

## Repositories (`sagnex-suite`)

The personal planning suite consists of three strictly independent repositories (no monorepo merge, no Git submodules, linked via GitHub topic `sagnex-suite`):

| Repository | GitHub Remote | Local Convention | Primary Entrypoints |
|---|---|---|---|
| **Sagnex** (Long-term DAG & Focus) | https://github.com/DestineG/Sagnex | `D:\Projects\tools\Sagnex` | `D:\Projects\tools\skills\sagnex\scripts\sagnex.cmd` · `packages/mcp/dist/index.js` |
| **Slip** (Standalone Desktop Scratchpad) | https://github.com/DestineG/Slip | `D:\Projects\tools\Slip` | `desktop/src-tauri/target/release/slip-desktop.exe` · `target/release/slip.exe` · `packages/slip-mcp/dist/index.js` |
| **skills** (Agent Skills & Bridge) | https://github.com/DestineG/skills | `D:\Projects\tools\skills` | [`sagnex/`](./sagnex/) · [`sagnex-slip-bridge/`](./sagnex-slip-bridge/) |

## Skills
- [`sagnex`](./sagnex/) — Operate Sagnex events (project/domain/practice/collection), Focus working set, DAG planning, head nodes, progress/comments, timelines, and digests via `@sagnex/cli` or `@sagnex/mcp`.
- [`sagnex-slip-bridge`](./sagnex-slip-bridge/) — External AI-Agent bridge & private ledger syncing Sagnex Focus and standalone Slip desktop sticky notes while keeping Slip 100% Sagnex-free.
- [`colab-drive-bridge`](./colab-drive-bridge/) — Universal automated bridge between Google Colab VMs and Google Drive (`rclone` + `colab-cli`).
- [`gh-cli`](./gh-cli/) — Operate GitHub repositories, PRs, issues, Actions, and releases via official `gh` CLI.
- [`video-summarizer`](./video-summarizer/) — Multi-site video subtitle/audio extractor and summarizer (Bilibili, YouTube, and `yt-dlp` fallback).
- [`strata-helper`](./strata-helper/) — Offload 256K long-context reading, bulk text processing, and second-opinion code review to a self-hosted Strata LLM endpoint.
- [`proxy-monitor`](./proxy-monitor/) — Benchmark & continuously monitor local proxies / airport nodes for AI-coding readiness (AI endpoint reachability, exit drift, stream/idle survival, peak latency) with multi-source compare and PASS/WARNING/FAIL grading.
- [`agy-token-stats`](./agy-token-stats/) — Offline, zero-dependency analyzer of local Antigravity token usage from conversation transcripts, by subscription window (Ultra / billing cycle / today / 7d / custom), model group, daily trend, and top conversations.
- [`drawio`](./drawio/) — Create draw.io diagrams (flowcharts, architecture, ER, sequence, class, network, mockups) as `.drawio` files, with Mermaid conversion and PNG/SVG/PDF export.
- [`handoff`](./handoff/) — Session self-summary & cross-machine resume: distill the current session into a minimal resume prompt, store it centrally (`D:\Projects\notes\handoffs`), and restore it in Antigravity / Claude Code / Codex with drift checks and secret blocking.
- [`team-architect`](./team-architect/) — Design multi-agent teams by project risk, bind roles to available models and hosts, and plan isolated execution and independent reviews.
- [`gcp-iso-tunnel`](./gcp-iso-tunnel/) — Provision, blue-green migrate/downgrade, verify SSH/nftables isolation, audit idle resources & self-paid monthly costs, and safely tear down minimal GCP Compute Engine `iso-tunnel` VPS instances.
- [`vm-isolated-env`](./vm-isolated-env/) — Lightweight wrapper that locates (or privately clones) the `vm-isolated-env` toolkit and drives `iso.ps1` for a dual-VM isolated Ubuntu desktop on Windows + VMware (preflight gate, deploy, gateway exit switch/seal/refresh, workstation create/migrate/harden, zero-leak verify), closing the loop with `gcp-iso-tunnel`.
