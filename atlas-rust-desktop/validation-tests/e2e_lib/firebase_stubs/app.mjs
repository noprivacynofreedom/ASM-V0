// Stand-in for firebase/app, used only by the shell test build (e2e_lib/shell_build.mjs). No network, no Google.
export const initializeApp = config => ({ options: config });
