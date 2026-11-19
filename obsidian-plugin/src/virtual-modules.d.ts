/** True in dev builds and tests (esbuild.config.mjs / vitest config `define`); false in production builds. */
declare const __EVOWIKI_DEV__: boolean;

declare module "virtual:evoui-frame" {
  const frame: { code: string; hash: string };
  export default frame;
}
