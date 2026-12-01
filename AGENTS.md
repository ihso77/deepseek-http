# Project Agent Instructions

- A library of 69 skills is installed under `~/.agents/skills/` (hackerai-* and strix-*).
- When a task matches a skill's description, load and follow that skill automatically (use the `skill` tool) without waiting for a slash command.
- The same skills are mirrored in this project's `skills/` folder and indexed in `skills/INDEX.md` for the web app's AI.
- Prefer using these skills over ad-hoc approaches.
- For vulnerability scans: use DEEP mode (strix-scan_modes-deep.md), not quick. Go deep: enumerate subdomains, analyze pages, forms, parameters, JS, cookies, headers, TLS, DNS, APIs, admin panels, backup files.
- Break work into ordered steps (recon → headers → pages → params → XSS → SQLi → SSRF → IDOR → auth → report) and execute each fully before moving on.
- Review findings per fix_verification, counterevidence, severity_calibration before final report.