---
description: Lean ERP frontend rules
applyTo: 'frontend/src/**'
---

Follow root AGENTS.md. Use TypeScript, shared src/api and src/utils/request.ts, Element Plus and accessible forms. Navigation and actions must match backend roles; never calculate authoritative monetary results on the client. Keep the core navigation entries listed in AGENTS.md and the /erp/ base path.

Reproduce the user's task with the matching role, filters and viewport. When a screenshot or recording is available, identify the control, action and visible outcome. For asynchronous screens, wait for the relevant response and rendered result. Verify a saved value by reloading the record. For approval flows, check what the requester and reviewer each see before and after the action. Use the existing decimal helpers for price and amount previews.
