import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import nariaFontAssets from './vite.naria-fonts.mjs';

export default defineConfig({
  plugins: [nariaFontAssets(), react()],
  // 개발 서버는 ./liveprobe.sh open으로 연 화면의 API를 쓴다.
  server: { proxy: { '/api': 'http://127.0.0.1:4175' } },
});
