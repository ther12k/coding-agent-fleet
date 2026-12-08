import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
export default defineConfig({root:'ui',plugins:[react()],server:{host:'127.0.0.1',port:5173,proxy:{'/v1':process.env.BROKER_DEV_URL || 'http://127.0.0.1:3000','/kanban.md':process.env.BROKER_DEV_URL || 'http://127.0.0.1:3000'}},build:{outDir:'../console',emptyOutDir:true,cssCodeSplit:false,rollupOptions:{output:{entryFileNames:'app.js',inlineDynamicImports:true,assetFileNames:'style[extname]'}}}});
