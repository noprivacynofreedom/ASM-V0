// Stand-in for firebase/firestore in the shell test build: a tiny in-memory store. The test user's profile exists,
// so the IED page opens as a signed-in player. Nothing leaves the page. Only what the shell uses is here.
const store = new Map();
store.set("users/test-uid", { uid: "test-uid", handle: "test_operator", displayName: "Test Operator", teamName: "Blue", role: "player", requestedRole: "none", status: "active" });
if (typeof window !== "undefined") window.__fakeFirestore = store;
const subs = new Set();   // { ref, cb }
const matches = (data, cons) => cons.every(c => c.op === "==" ? data[c.field] === c.value : true);
const docSnap = path => ({ id: path.split("/").pop(), exists: () => store.has(path), data: () => store.get(path), ref: { path } });
function querySnap(q) {
  const docs = [...store.entries()].filter(([p, d]) => p.startsWith(q.path + "/") && !p.slice(q.path.length + 1).includes("/") && matches(d, q.constraints || []))
    .map(([p]) => docSnap(p));
  return { docs, size: docs.length, empty: docs.length === 0, forEach: fn => docs.forEach(fn), docChanges: () => [] };
}
const fire = () => subs.forEach(s => s.cb(s.ref.kind === "query" ? querySnap(s.ref) : docSnap(s.ref.path)));
export const getFirestore = () => ({});
export const doc = (_db, ...segs) => ({ kind: "doc", path: segs.join("/") });
export const collection = (_db, ...segs) => ({ kind: "collection", path: segs.join("/") });
export const where = (field, op, value) => ({ field, op, value });
export const query = (col, ...constraints) => ({ kind: "query", path: col.path, constraints });
export const getDoc = async ref => docSnap(ref.path);
export const getDocFromServer = getDoc;
export const onSnapshot = (ref, cb) => {
  const s = { ref, cb }; subs.add(s);
  queueMicrotask(() => cb(ref.kind === "query" ? querySnap(ref) : docSnap(ref.path)));
  return () => subs.delete(s);
};
export const setDoc = async (ref, data) => { store.set(ref.path, { ...data }); fire(); };
export const updateDoc = async (ref, data) => { store.set(ref.path, { ...(store.get(ref.path) || {}), ...data }); fire(); };
export const deleteDoc = async ref => { store.delete(ref.path); fire(); };
export const serverTimestamp = () => Date.now();
