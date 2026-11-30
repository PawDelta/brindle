/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_BRINDLE_DAEMON_URL?: string;
  readonly VITE_BRINDLE_DAEMON_TOKEN?: string;
  readonly VITE_BRINDLE_TIMING?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
