import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { createHash } from 'crypto'
import { readFileSync, writeFileSync } from 'fs'
import { resolve } from 'path'
import wasm from 'vite-plugin-wasm'
import topLevelAwait from 'vite-plugin-top-level-await'

// Lets the browser refuse a changed script or stylesheet named in index.html. It reads
// the written files because other plugins still edit the chunks late in the build.
// Chunks loaded later are not covered.
const subresourceIntegrity = () => ({
  name: 'subresource-integrity',
  apply: 'build',
  writeBundle({ dir }) {
    const page = resolve(dir, 'index.html')
    const html = readFileSync(page, 'utf8').replace(/(?:src|href)="\/(assets\/[^"]+\.(?:js|css))"/g, (attribute, file) => {
      const hash = createHash('sha384').update(readFileSync(resolve(dir, file))).digest('base64')
      return `${attribute} integrity="sha384-${hash}"`
    })
    writeFileSync(page, html)
  },
})

export default defineConfig({
  plugins: [
    react({
      jsxRuntime: 'automatic',
      fastRefresh: true,
    }),
    wasm(),
    topLevelAwait(),
    subresourceIntegrity(),
  ],

  // Development server + proxy to Django
  server: {
    port: 5173,
    host: true,
    strictPort: false,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        secure: false,
      },
      '/auth': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        secure: false,
      },
      '/dj-rest-auth': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        secure: false,
      },
      '/ws': {
        target: 'ws://127.0.0.1:8000',
        ws: true,
        changeOrigin: true,
        secure: false,
      },
    },
  },

  // Pre-bundle commonly used dependencies
  optimizeDeps: {
    include: [
      'react',
      'react-dom/client',
      'react-router-dom',
      'axios',
      'styled-components',
      'react-hot-toast',
      'react-icons/fa',
      'lucide-react',
      'lodash',
      'framer-motion',
      'long',
      'crystals-kyber-js',
      'mlkem',
      // argon2-browser's dist/argon2-bundled.min.js (aliased to above) is a
      // UMD wrapper whose fallback branch assigns `this.argon2 = ...` when
      // no CJS/AMD loader is detected. Vite's dev server previously served
      // it as raw native ESM (excluded from pre-bundling) where top-level
      // `this` is `undefined`, throwing "Cannot set properties of
      // undefined (setting 'argon2')" and crashing the whole app the first
      // time anything imported it -- e.g. every route, since App.jsx
      // eagerly imports VaultUnlockModal -> hiddenVaultEnvelope.js ->
      // argon2-browser. Unlike pqc-kyber/tfhe, this file has no static
      // `import('*.wasm')`/`new URL('*.wasm', import.meta.url)` for esbuild
      // to choke on -- it fetches/base64-decodes the wasm binary at
      // runtime as plain JS -- so pre-bundling it (letting esbuild apply
      // its own CJS/UMD interop, which synthesizes the `module`/`exports`
      // context this file expects) is safe and resolves the crash.
      'argon2-browser',
      // Pure-JS CJS utility pulled in transitively by @tensorflow/tfjs-core
      // and @tensorflow/tfjs-backend-cpu (both excluded below for WASM
      // reasons). Vite doesn't pre-bundle a dependency's own deps once the
      // parent is excluded, so this file was served as raw CommonJS to the
      // browser -- which can't resolve its internal `require('./lib/alea')`
      // call, throwing "require is not defined" and crashing the whole app
      // the first time anything imports @tensorflow/tfjs (e.g. lazy-loaded
      // ML components). No WASM involved here, so it's safe to pre-bundle
      // on its own.
      'seedrandom',
    ],
    exclude: [
      // WASM-heavy packages: let Vite serve them as native ESM so .wasm
      // files are fetched separately rather than inlined by esbuild (which
      // cannot handle WASM imports during dep pre-bundling).
      'pqc-kyber',
      '@tensorflow/tfjs',
      '@tensorflow/tfjs-backend-webgl',
      '@tensorflow-models/universal-sentence-encoder',
      '@grpc/grpc-js',
      'firebase',
      'tfhe',
    ],
    esbuildOptions: {
      target: 'es2020',
      platform: 'browser',
    },
  },

  // ─── Build ───────────────────────────────────────────────────────────────
  build: {
    target: 'es2020',
    outDir: 'dist',
    // 'hidden' only leaves out the comment that points to a map: the .map files were
    // still in dist/ for anyone to download, and nothing uploaded them anywhere.
    sourcemap: false,
    chunkSizeWarningLimit: 1500,

    // these two options MUST live inside `build`, not at the root level
    minify: 'esbuild',
    cssCodeSplit: false,

    // commonjsOptions is a `build`-level option in Vite (passed to
    // @rollup/plugin-commonjs). Placing it at the root level was silently ignored.
    commonjsOptions: {
      transformMixedEsModules: true,
      include: [/node_modules/, /node_modules\/@tensorflow\/.*/],
    },

    rollupOptions: {
      // FIX: suppress the 15 "@__PURE__ annotation" warnings that come from
      // commented-out code inside crystals-kyber-js and mlkem node_modules.
      // Rollup cannot interpret @__PURE__ inside a comment; it removes them and
      // warns. Since these are third-party files we cannot change, we silence the
      // warning for node_modules only.
      onwarn(warning, warn) {
        if (
          warning.code === 'INVALID_ANNOTATION' &&
          warning.id?.includes('node_modules')
        ) {
          return; // suppress – the comment is removed automatically, no runtime impact
        }
        warn(warning); // keep all other warnings
      },

      // No `external`: it leaves a bare `import "crypto"` that no browser can load,
      // so the app never starts. Vite swaps Node modules for an empty stub instead.

      output: {
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined;

          // Firebase ─ 229 KB gzip, isolated for cache efficiency
          if (id.includes('/firebase/') || id.includes('/@firebase/')) {
            return 'firebase';
          }

          // TensorFlow.js ─ very large, lazy-loaded in the app
          if (id.includes('/@tensorflow/') || /\/tfjs[/-]/.test(id)) {
            return 'tensorflow';
          }

          // Post-quantum crypto ─ WASM-heavy
          if (
            id.includes('/pqc-kyber/') ||
            id.includes('/crystals-kyber-js/') ||
            id.includes('/mlkem/')
          ) {
            return 'pqc-crypto';
          }

          // Crypto primitives ─ argon2, noble curves, stablelib
          if (
            id.includes('/argon2-browser/') ||
            id.includes('/@noble/') ||
            id.includes('/@stablelib/')
          ) {
            return 'crypto-primitives';
          }

          // zxcvbn dictionaries ─ ~1.6 MB raw / ~840 KB gzip, and used by
          // exactly one caller: the adaptive-password strength gate's
          // `import()` inside loadDefaultEstimator.
          //
          // This entry is load-bearing, not tidiness. `manualChunks` below
          // ends with a catch-all that sends every unnamed node_modules
          // package to `vendor`, and `vendor` is EAGER (index.html loads it
          // directly). A named chunk is only fetched when something in the
          // loaded graph imports it, so naming zxcvbn here is what keeps the
          // dictionaries behind the dynamic import instead of on the critical
          // path for every user, including those who never open the feature.
          //
          // This was invisible until Phase 5: with no route mounting the
          // adaptive module (gap D1) Rollup dropped zxcvbn entirely, so the
          // catch-all never had anything to misplace. Verified by measuring
          // the `vendor` chunk with and without this entry.
          if (id.includes('/@zxcvbn-ts/')) {
            return 'zxcvbn';
          }

          // Chart libraries
          if (id.includes('/chart.js/') || id.includes('/react-chartjs-2/')) {
            return 'charts-vendor';
          }

          // Animation library
          if (id.includes('/framer-motion/')) {
            return 'animation-vendor';
          }

          // FIX for react-vendor circular dep: react-router-dom and @remix-run
          // depend on React, so they MUST be grouped with React here.
          // Previously react-router-dom fell into `vendor`, which imported
          // react-vendor, creating: vendor → react-vendor → vendor.
          if (
            id.includes('/node_modules/react/') ||
            id.includes('/node_modules/react-dom/') ||
            id.includes('/node_modules/scheduler/') ||
            id.includes('/node_modules/react-router') ||  // react-router + react-router-dom
            id.includes('/node_modules/@remix-run/')       // react-router-dom internals
          ) {
            return 'react-vendor';
          }

          // NOTE: three-vendor has been intentionally removed.
          //
          // The previous config had:
          //   three-vendor -> vendor -> three-vendor   (circular chunk warning)
          //
          // This happened because @react-three/drei and @react-three/fiber depend
          // on packages (draco3d, meshopt_decoder, maath, camera-controls, etc.)
          // that landed in `vendor`, and those packages in turn imported Three.js
          // internals, completing the cycle.
          //
          // The fix is to merge Three.js into `vendor`. Yes, `vendor` grows from
          // ~795 KB to ~1.55 MB (ungzip), but it gzips to ~467 KB, the circular
          // warning is eliminated, and chunking is simpler.
          //
          // If you later want to re-separate Three.js, you must also add ALL of
          // its transitive dependencies to the same chunk (draco3d, meshopt_decoder,
          // maath, camera-controls, @monogrid/gainmap-js, suspend-react, troika-*,
          // potpack, etc.) to avoid reintroducing the cycle.

          // Everything else from node_modules
          return 'vendor';
        },
      },
    },
  },

  // Path resolution
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
      '@components': resolve(__dirname, 'src/Components'),
      '@services': resolve(__dirname, 'src/services'),
      '@contexts': resolve(__dirname, 'src/contexts'),
      '@utils': resolve(__dirname, 'src/utils'),
      '@hooks': resolve(__dirname, 'src/hooks'),
      '@workers': resolve(__dirname, 'src/workers'),
      // Fix for argon2-browser WASM issue in some bundler modes
      'argon2-browser': 'argon2-browser/dist/argon2-bundled.min.js',
    },
    extensions: ['.js', '.jsx', '.ts', '.tsx', '.json'],
  },

  // Removes these calls when minifying, so only from builds. console.error and
  // console.warn stay: errorTracker reports errors through console.error.
  esbuild: {
    pure: ['console.log', 'console.info', 'console.debug'],
  },

  // Expose `globalThis` as `global` for CJS shims
  define: {
    global: 'globalThis',
  },

  // Include WASM files as static assets
  assetsInclude: ['**/*.wasm'],

  // Workers must emit ES modules for WASM workers (kyberService web worker)
  worker: {
    format: 'es',
  },

  // Persistent cache for faster rebuilds
  cacheDir: process.env.VITE_CACHE_DIR || 'node_modules/.vite',

  clearScreen: true,
})
