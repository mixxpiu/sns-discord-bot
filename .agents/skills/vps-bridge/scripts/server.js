const http = require('http');
const fs = require('fs');
const path = require('path');
const { Client } = require('ssh2');

const configPath = path.join(__dirname, 'config.json');
const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));

let conn = null;
let isConnected = false;
let isConnecting = false;
let idleTimeout = null;

const logPath = path.join(__dirname, 'bridge.log');
function log(msg) {
  const line = `[${new Date().toISOString()}] ${msg}\n`;
  try {
    fs.appendFileSync(logPath, line);
  } catch {}
}

function resetIdleTimer() {
  if (idleTimeout) clearTimeout(idleTimeout);
  const minutes = config.idleTimeoutMinutes || 60;
  idleTimeout = setTimeout(() => {
    log(`Idle for ${minutes} minutes. Shutting down bridge.`);
    cleanupAndExit();
  }, minutes * 60 * 1000);
}

function connectSSH() {
  return new Promise((resolve, reject) => {
    if (isConnected && conn) return resolve(conn);
    if (isConnecting) {
      const check = setInterval(() => {
        if (isConnected && conn) {
          clearInterval(check);
          resolve(conn);
        }
      }, 100);
      return;
    }

    isConnecting = true;
    log(`Connecting to ${config.username}@${config.host}:${config.port}...`);

    let privateKey;
    try {
      privateKey = fs.readFileSync(config.privateKeyPath);
    } catch (err) {
      isConnecting = false;
      log(`Error reading private key: ${err.message}`);
      return reject(err);
    }

    const newConn = new Client();
    newConn.on('ready', () => {
      isConnected = true;
      isConnecting = false;
      conn = newConn;
      resetIdleTimer();
      log(`SSH connection established to ${config.host}`);
      resolve(newConn);
    });

    newConn.on('error', (err) => {
      log(`SSH error: ${err.message}`);
      isConnected = false;
      isConnecting = false;
      conn = null;
    });

    newConn.on('close', () => {
      log('SSH connection closed');
      isConnected = false;
      isConnecting = false;
      conn = null;
    });

    newConn.on('end', () => {
      isConnected = false;
      isConnecting = false;
      conn = null;
    });

    try {
      newConn.connect({
        host: config.host,
        port: config.port || 22,
        username: config.username,
        privateKey,
        keepaliveInterval: 15000,
        keepaliveCountMax: 3,
        readyTimeout: 20000,
      });
    } catch (err) {
      isConnecting = false;
      reject(err);
    }
  });
}

function cleanupAndExit() {
  if (idleTimeout) clearTimeout(idleTimeout);
  if (conn) {
    try { conn.end(); } catch {}
  }
  process.exit(0);
}

process.on('SIGINT', cleanupAndExit);
process.on('SIGTERM', cleanupAndExit);

const server = http.createServer(async (req, res) => {
  resetIdleTimer();

  if (req.method === 'GET' && req.url === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    return res.end(JSON.stringify({
      status: isConnected ? 'ready' : (isConnecting ? 'connecting' : 'disconnected'),
      host: config.host,
      uptime: process.uptime()
    }));
  }

  if (req.method === 'POST' && req.url === '/stop') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ message: 'Stopping bridge server...' }));
    setTimeout(cleanupAndExit, 500);
    return;
  }

  if (req.method === 'POST' && req.url === '/exec') {
    let body = '';
    req.on('data', chunk => { body += chunk; });
    req.on('end', async () => {
      let cmd = '';
      try {
        const json = JSON.parse(body);
        cmd = json.cmd;
      } catch {
        cmd = body.trim();
      }

      if (!cmd) {
        res.writeHead(400, { 'Content-Type': 'application/json' });
        return res.end(JSON.stringify({ error: 'Missing cmd parameter' }));
      }

      try {
        const activeConn = await connectSSH();
        const startTime = Date.now();

        activeConn.exec(cmd, (err, stream) => {
          if (err) {
            log(`Exec error for "${cmd}": ${err.message}`);
            res.writeHead(500, { 'Content-Type': 'application/json' });
            return res.end(JSON.stringify({ error: err.message }));
          }

          let stdout = '';
          let stderr = '';

          stream.on('data', data => {
            stdout += data.toString('utf8');
          });

          stream.stderr.on('data', data => {
            stderr += data.toString('utf8');
          });

          stream.on('close', (code, signal) => {
            const durationMs = Date.now() - startTime;
            res.writeHead(200, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify({
              stdout,
              stderr,
              exitCode: code !== null ? code : (signal ? 1 : 0),
              durationMs
            }));
          });
        });
      } catch (err) {
        log(`Connection failed: ${err.message}`);
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: `Connection failed: ${err.message}` }));
      }
    });
    return;
  }

  res.writeHead(404, { 'Content-Type': 'text/plain' });
  res.end('Not found');
});

const port = config.localPort || 4040;
server.listen(port, '127.0.0.1', () => {
  log(`Bridge server listening on http://127.0.0.1:${port}`);
  resetIdleTimer();
  connectSSH().catch(err => {
    log(`Initial connect failed: ${err.message}`);
  });
});
