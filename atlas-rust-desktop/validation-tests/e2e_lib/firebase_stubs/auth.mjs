// Stand-in for firebase/auth in the shell test build. The "signed in" account is a made-up test user.
// Nothing here talks to Google. The test can change the user through window.__fakeFirebase.
const user = {
  uid: "test-uid", email: "test.user@example.invalid", emailVerified: true, displayName: "Test User", isAnonymous: false,
  providerData: [{ providerId: "password", email: "test.user@example.invalid" }], tenantId: null,
  getIdToken: async () => "test-token", reload: async () => {},
};
const listeners = new Set();
let current = user;
if (typeof window !== "undefined") {
  window.__fakeFirebase = { signOutNow() { current = null; listeners.forEach(l => l(null)); }, user };
}
export const getAuth = () => ({ get currentUser() { return current; } });
export const onAuthStateChanged = (_auth, cb) => { listeners.add(cb); queueMicrotask(() => cb(current)); return () => listeners.delete(cb); };
export class GoogleAuthProvider { setCustomParameters() {} static credential() { return {}; } }
export const getRedirectResult = async () => null;
export const signInWithPopup = async () => ({ user });
export const signInWithRedirect = async () => {};
export const signInWithCredential = async () => ({ user });
export const signInWithEmailAndPassword = async () => ({ user });
export const createUserWithEmailAndPassword = async () => ({ user });
export const sendEmailVerification = async () => {};
export const updateProfile = async () => {};
export const signOut = async () => { window.__fakeFirebase.signOutNow(); };
