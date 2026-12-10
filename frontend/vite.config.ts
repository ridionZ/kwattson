import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Built into kwattson/web/static/ and served by the Python app: index.html at /,
// assets at /static/. The server replaces __CSP_NONCE__ in index.html on every request.
export default defineConfig(({ mode }) => ({
  base: mode === 'demo' ? (process.env.PAGES_BASE_PATH || '/kwattson/') : '/static/',
  plugins: [react(), ...(mode === 'demo' ? [{
    name: 'static-demo-policy',
    transformIndexHtml() {
      return [{tag:'meta',attrs:{'http-equiv':'Content-Security-Policy',content:"default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; require-trusted-types-for 'script'; trusted-types 'none'"},injectTo:'head-prepend' as const}];
    },
  }] : [])],
  // Vite puts nonce="__CSP_NONCE__" on the entry script, preloads and stylesheet links;
  // the server substitutes the real per-request nonce.
  html: mode === 'demo' ? undefined : { cspNonce: '__CSP_NONCE__' },
  build: {
    outDir: mode === 'demo' ? 'dist-demo' : '../kwattson/web/static',
    emptyOutDir: true,
    assetsInlineLimit: 0, // fonts/images as files (font-src/img-src 'self')
    chunkSizeWarningLimit: 700,
  },
  server: {
    port: 5173,
    proxy: { '/api': { target: 'http://localhost:8771', changeOrigin: false } },
  },
}));
