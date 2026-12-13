---
name: vps-bridge
description: Run commands, inspect logs, and manage services on the remote VPS through the persistent SSH bridge.
---

# VPS Bridge

Use this skill for remote VPS operations.

## Connection

- Host: `209.23.13.165`
- User: `root`
- Runtime: Debian 12, Node.js 22
- Bridge endpoint: `http://127.0.0.1:4040`
- Runtime directory: `C:/Users/Young Piu/.ssh/bridge`

Always use the `vps` command instead of raw `ssh`:

```powershell
vps "uptime"
vps "pm2 status"
vps "tail -n 100 /var/log/syslog"
```

Quote commands containing pipes, redirects, operators, or nested quotes.

## Bridge management

```powershell
vps --status
vps --log
vps --stop
```

The bridge keeps one SSH connection alive and shuts down after the configured
idle timeout. The default timeout is 60 minutes.

The bridge implementation is kept in `scripts/cli.js` and `scripts/server.js`.
