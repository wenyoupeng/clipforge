import { spawn, spawnSync } from "node:child_process";

const serial = (process.env.ADB_SERIAL || "").trim();

function connectWirelessAdb() {
  if (!serial) {
    return;
  }
  spawnSync("adb", ["connect", serial], { stdio: "ignore" });
}

connectWirelessAdb();
if (serial) {
  setInterval(connectWirelessAdb, 15000).unref();
}

const child = spawn("node", ["dist/index.js"], { stdio: "inherit" });
child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code ?? 0);
});
