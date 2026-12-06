import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
export const PROJECT = resolve(process.env.FEIYU_PROJECT || dirname(fileURLToPath(import.meta.url))).replace(/\\/g, "/");
export const HOME = resolve(process.env.FEIYU_HOME || dirname(PROJECT)).replace(/\\/g, "/");
export const homePath = (...parts) => [HOME, ...parts].join("/");
export const projectPath = (...parts) => [PROJECT, ...parts].join("/");
export const dshToolsPath = () => {
  const bootstrap = process.env.DSH_DESKTOP_DSH_BOOTSTRAP;
  if (bootstrap) return bootstrap.replace(/[\\/]lib[\\/]desktop-cli\.js$/i, "") + "/node_modules/@deepseek-ai/dsh-tools/lib/index.js";
  const app = process.env.DSH_DESKTOP_APP_EXECUTABLE;
  return resolve(dirname(app || process.execPath), "resources/app.asar/node_modules/@deepseek-ai/dsh-tools/lib/index.js");
};
