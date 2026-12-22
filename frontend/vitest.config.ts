import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    css: { include: /styles\.css/ }, // read by styles.test.ts; empty otherwise
    include: ["src/**/*.test.{ts,tsx}"],
    maxWorkers: 1,
    fileParallelism: false,
    restoreMocks: true,
  },
});
