import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Build straight into the package so `iwiki serve` is a single process with no
// separate static host to configure.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: '../src/iwiki/web/static',
    emptyOutDir: true,
  },
  server: {
    // During development the API runs separately on 8787.
    proxy: { '/api': { target: 'http://127.0.0.1:8787', changeOrigin: true } },
  },
})
