// The community plugin directory's review rules (eslint-plugin-obsidianmd, recommended), run on the plugin as shipped.
import { defineConfig, globalIgnores } from "eslint/config";
import obsidianmd from "eslint-plugin-obsidianmd";

export default defineConfig([
  globalIgnores(["node_modules", "main.js", "test-vault", "scripts", "test", "*.config.mjs", "*.config.ts", "**/*.test.ts", "src/**/*-test-kit.ts"]),
  ...obsidianmd.configs.recommended,
  { languageOptions: { parserOptions: { projectService: { allowDefaultProject: ["eslint.store.config.mjs"] }, tsconfigRootDir: import.meta.dirname } } },
]);
