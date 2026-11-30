import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';

export default defineConfig({
  envPrefix: ['VITE_API_BASE_URL', 'VITE_LOCAL_RPC_URL'],
  server: {
    fs: {
      allow: [
        fileURLToPath(new URL('.', import.meta.url)),
        fileURLToPath(new URL('../contracts/artifacts/', import.meta.url)),
        fileURLToPath(new URL('../contracts/deployments/', import.meta.url)),
      ],
    },
  },
});
