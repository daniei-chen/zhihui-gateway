export {};

declare global {
  interface Window {
    zhihuiDesktop?: {
      isDesktop: true;
      version(): Promise<string>;
      checkForUpdates(): Promise<void>;
    };
  }
}
