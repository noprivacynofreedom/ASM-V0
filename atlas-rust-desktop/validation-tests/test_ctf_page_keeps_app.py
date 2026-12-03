"""The CTF page must never blank the whole app.

A build made without atlas-rust-desktop/.env has no Firebase key. getAuth() then threw while the
CTF page was loading, nothing caught it, and React removed every part of the app, top bar included.

Static checks: they read the sources, they do not run the frontend.
"""
import pathlib
import re
import unittest

DESKTOP = pathlib.Path(__file__).resolve().parents[1]
REPO = DESKTOP.parent


def read(*parts):
    return DESKTOP.joinpath(*parts).read_text(encoding="utf-8")


class FirebaseWithoutKeyTests(unittest.TestCase):
    def test_auth_is_only_created_when_a_key_is_present(self):
        src = read("src", "features", "ctf", "firebase.ts")
        self.assertIn("export const firebaseConfigured = Boolean(firebaseConfig.apiKey)", src)
        self.assertEqual(src.count("getAuth(app"), 1)
        self.assertRegex(src, r"export const auth = firebaseConfigured \? getAuth\(app\)")
        self.assertRegex(src, r"if \(firebaseConfigured\) void testConnection\(\);")

    def test_ctf_page_says_so_instead_of_starting_sign_in(self):
        src = read("src", "features", "ctf", "App.tsx")
        body = src[src.index("export default function App()"):]
        guard = body.index("if (!firebaseConfigured)")
        self.assertLess(guard, body.index("<AuthProvider>"))


class OnePageCannotBlankTheAppTests(unittest.TestCase):
    def test_every_lazy_page_is_inside_an_error_boundary(self):
        src = read("src", "App.tsx")
        pages = re.findall(r"const (\w+) = lazy\(", src)
        self.assertGreaterEqual(len(pages), 3)
        for page in pages:
            self.assertRegex(
                src, r"<PaneBoundary key=['\"]\w+['\"][^>]*><Suspense[^\n]{0,200}?<%s(?: [^>]*)?/></Suspense></PaneBoundary>" % page,
                f"{page} has no error boundary")

    def test_boundary_catches_render_errors(self):
        src = read("src", "features", "PaneBoundary.tsx")
        self.assertIn("static getDerivedStateFromError", src)
        self.assertIn('role="alert"', src)

    def test_boundary_does_not_use_the_message_to_tell_if_it_failed(self):
        # new Error('') has an empty message. If that looks like "no error", the boundary renders
        # the crashing page again and React blanks the whole app.
        src = read("src", "features", "PaneBoundary.tsx")
        self.assertIn("state: { error: string | null } = { error: null };", src)
        self.assertIn("if (this.state.error === null) return this.props.children;", src)
        self.assertIn(">{this.state.error}</p>", src)  # a message that is there is still shown


class BuildWarnsTests(unittest.TestCase):
    def test_build_warns_when_the_firebase_key_is_missing(self):
        src = REPO.joinpath("build-release.ps1").read_text(encoding="utf-8-sig")
        self.assertRegex(src, r"WARNING:[^\n]*VITE_FIREBASE_API_KEY")


if __name__ == "__main__":
    unittest.main()
