import { spawn } from "node:child_process";

const serial = (process.env.ADB_SERIAL || "").trim();
let connecting = false;

function connectWirelessAdb() {
  if (!serial || connecting) {
    return;
  }
  connecting = true;
  const adb = spawn("adb", ["connect", serial], { stdio: "ignore" });
  const timeout = setTimeout(() => adb.kill("SIGKILL"), 10000);
  const finish = () => {
    clearTimeout(timeout);
    connecting = false;
  };
  adb.on("close", finish);
  adb.on("error", finish);
}

connectWirelessAdb();
if (serial) {
  setInterval(connectWirelessAdb, 15000).unref();
}

const child = spawn("node", ["dist/index.js"], { stdio: "inherit" });
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => child.kill(signal));
}
child.on("exit", (code) => {
  process.exit(code ?? 0);
});
