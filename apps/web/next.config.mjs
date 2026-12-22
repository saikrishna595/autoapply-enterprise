/** @type {import('next').NextConfig} */
const config = {
  ...(process.env.CLOUDFLARE_PAGES === "true" ? { output: "export" } : {}),
  turbopack: { root: process.cwd() },
};
export default config;
