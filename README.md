# Personal Antigravity Skills

Personal agent skills repository, where each skill lives in its own directory with independent `uv` / `pyproject.toml` dependency management.

## Skills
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
