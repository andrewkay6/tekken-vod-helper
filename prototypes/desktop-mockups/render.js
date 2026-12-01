// Render each .win in mockups.html to its own PNG. Usage: electron render.js <html> <outdir> id:name ...
const { app, BrowserWindow } = require("electron");
const fs = require("fs");
const path = require("path");

const [html, out, ...pairs] = process.argv.slice(2).filter((a) => !a.startsWith("--"));
app.disableHardwareAcceleration();
app.whenReady().then(async () => {
  const win = new BrowserWindow({ width: 1700, height: 1200, show: false, webPreferences: { offscreen: true } });
  await win.loadFile(html);
  await new Promise((r) => setTimeout(r, 2500)); // web fonts and images
  for (const pair of pairs) {
    const [id, name] = pair.split(":");
    const rect = await win.webContents.executeJavaScript(`(() => {
      const el = document.getElementById(${JSON.stringify(id)});
      el.scrollIntoView({block: 'start'});
      const r = el.getBoundingClientRect();
      return {x: Math.round(r.left), y: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height)};
    })()`);
    await new Promise((r) => setTimeout(r, 300));
    const img = await win.webContents.capturePage(rect);
    fs.writeFileSync(path.join(out, name + ".png"), img.toPNG());
    console.log("rendered", name, rect.width + "x" + rect.height);
  }
  app.quit();
});
