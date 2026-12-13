const http = require('http');
const fs = require('fs');
const path = require('path');
const { spawn, spawnSync } = require('child_process');

const configPath = path.join(__dirname, 'config.json');
const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
const port = config.localPort || 4040;

function request(method, pathUrl, data, timeoutMs = 60000) {
  return new Promise((resolve, reject) => {
    const postData = data ? JSON.stringify(data) : null;
    const req = http.request({
      hostname: '127.0.0.1',
      port,
      path: pathUrl,
      method,
      headers: postData ? {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(postData)
      } : {}
    }, (res) => {
      let body = '';
      res.on('data', chunk => { body += chunk; });
      res.on('end', () => {
        try {
          resolve({ status: res.statusCode, data: JSON.parse(body) });
        } catch {
          resolve({ status: res.statusCode, data: body });
        }
      });
    });

    req.on('error', reject);
    req.setTimeout(timeoutMs, () => {
      req.destroy();
      reject(new Error('Request timeout'));
    });

    if (postData) req.write(postData);
    req.end();
  });
}

async function isServerRunning() {
  try {
    const res = await request('GET', '/health', null, 500);
    return res.status === 200;
  } catch {
    return false;
  }
}

async function ensureServerRunning() {
  if (await isServerRunning()) return true;

  const serverScript = path.join(__dirname, 'server.js');
  try {
    const child = spawn(process.execPath, [serverScript], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true
    });
    child.unref();

    const start = Date.now();
    while (Date.now() - start < 6000) {
      await new Promise(r => setTimeout(r, 200));
      try {
        const res = await request('GET', '/health', null, 500);
        if (res.status === 200 && res.data && res.data.status === 'ready') {
          return true;
        }
      } catch {}
    }
  } catch {}
  return false;
}

function runDirectSSH(cmd) {
  const result = spawnSync('ssh', [
    '-i', config.privateKeyPath,
    '-p', String(config.port || 22),
    `${config.username}@${config.host}`,
    cmd
  ], { stdio: 'inherit' });
  process.exit(result.status || 0);
}

async function main() {
  const args = process.argv.slice(2);

  if (args.length === 0 || args[0] === '--help' || args[0] === '-h') {
    console.log(`VPS Persistent SSH Bridge`);
    console.log(`Target: ${config.username}@${config.host}`);
    console.log(`\nUsage:`);
    console.log(`  vps <command>         Execute command on VPS (fast via persistent connection)`);
    console.log(`  vps --status          Check connection status`);
    console.log(`  vps --stop            Stop persistent background bridge`);
    console.log(`  vps --log             View latest logs\n`);
    process.exit(0);
  }

  if (args[0] === '--status') {
    try {
      const res = await request('GET', '/health', null, 1000);
      console.log('Bridge Server:', res.data);
    } catch {
      console.log('Bridge Server is stopped.');
    }
    process.exit(0);
  }

  if (args[0] === '--stop') {
    try {
      const res = await request('POST', '/stop', null, 2000);
      console.log(res.data.message || 'Bridge stopped.');
    } catch {
      console.log('Bridge was not running.');
    }
    process.exit(0);
  }

  if (args[0] === '--log') {
    const logPath = path.join(__dirname, 'bridge.log');
    if (fs.existsSync(logPath)) {
      const lines = fs.readFileSync(logPath, 'utf8').trim().split('\n');
      console.log(lines.slice(-25).join('\n'));
    } else {
      console.log('No log file found.');
    }
    process.exit(0);
  }

  const cmd = args.join(' ');
  const bridgeReady = await ensureServerRunning();

  if (bridgeReady) {
    try {
      const res = await request('POST', '/exec', { cmd });
      if (res.data.stdout) process.stdout.write(res.data.stdout);
      if (res.data.stderr) process.stderr.write(res.data.stderr);
      if (res.data.error) {
        console.error('Remote error:', res.data.error);
      }
      process.exit(res.data.exitCode || 0);
    } catch (err) {
      console.error(`[Bridge Error: ${err.message}] Falling back to direct SSH...`);
      runDirectSSH(cmd);
    }
  } else {
    runDirectSSH(cmd);
  }
}

main();
