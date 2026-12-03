import type { PracticeTarget } from '../types';

/**
 * Curated catalog of real, free, legal hacking-practice targets.
 * Shipped with the app (never written to Firestore). Per-user status is tracked
 * separately in the `practice` collection. Every URL is a public, free, intentionally
 * vulnerable / training site that invites you to practice on it. No targets that
 * require payment to start, and nothing that points at a real third party you are not
 * authorised to test.
 *
 * Keep ids stable: they are the key for per-user PracticeProgress. Append new targets,
 * do not renumber existing ones.
 */
export const PRACTICE_TARGETS: PracticeTarget[] = [
  // ---- Web ----
  {
    id: 'portswigger-academy',
    name: 'Web Security Academy',
    platform: 'PortSwigger',
    category: 'Web',
    difficulty: 'Beginner',
    url: 'https://portswigger.net/web-security',
    summary:
      'Free, structured web-security labs from the makers of Burp Suite. Hands-on, graded, covers every OWASP class.',
  },
  {
    id: 'portswigger-sqli',
    name: 'SQL Injection labs',
    platform: 'PortSwigger',
    category: 'Web',
    difficulty: 'Beginner',
    url: 'https://portswigger.net/web-security/sql-injection',
    summary: 'The SQL-injection track of the Academy: from a basic bypass up to blind, time-based and out-of-band.',
  },
  {
    id: 'portswigger-xss',
    name: 'Cross-site scripting labs',
    platform: 'PortSwigger',
    category: 'Web',
    difficulty: 'Intermediate',
    url: 'https://portswigger.net/web-security/cross-site-scripting',
    summary: 'Reflected, stored and DOM XSS labs with a live exploit server to fire payloads at.',
  },
  {
    id: 'hacker101-ctf',
    name: 'Hacker101 CTF',
    platform: 'HackerOne',
    category: 'Web',
    difficulty: 'Beginner',
    url: 'https://ctf.hacker101.com/',
    summary: 'Free web CTF from HackerOne with video lessons. Flags can unlock private bug-bounty invites.',
  },
  {
    id: 'google-xss-game',
    name: 'XSS Game',
    platform: 'Google',
    category: 'Web',
    difficulty: 'Beginner',
    url: 'https://xss-game.appspot.com/',
    summary: "Google's six-level XSS warm-up. Short, sharp, no signup — good first taste of injection.",
  },

  // ---- Linux / privesc / shell ----
  {
    id: 'overthewire-bandit',
    name: 'Bandit',
    platform: 'OverTheWire',
    category: 'Linux',
    difficulty: 'Beginner',
    url: 'https://overthewire.org/wargames/bandit/',
    summary: 'The canonical starting wargame. SSH in and learn the Linux command line through 30+ levels.',
  },
  {
    id: 'overthewire-natas',
    name: 'Natas',
    platform: 'OverTheWire',
    category: 'Web',
    difficulty: 'Beginner',
    url: 'https://overthewire.org/wargames/natas/',
    summary: 'Server-side web-security wargame: each level hides the password for the next in the web app.',
  },
  {
    id: 'overthewire-leviathan',
    name: 'Leviathan',
    platform: 'OverTheWire',
    category: 'Linux',
    difficulty: 'Beginner',
    url: 'https://overthewire.org/wargames/leviathan/',
    summary: 'Gentle intro to local privilege escalation and poking at setuid binaries.',
  },

  // ---- Binary exploitation / pwn / reversing ----
  {
    id: 'pwn-college',
    name: 'pwn.college',
    platform: 'ASU',
    category: 'Pwn',
    difficulty: 'Intermediate',
    url: 'https://pwn.college/',
    summary: "Arizona State's free, deep course on binary exploitation and systems security. Belts, not just labs.",
  },
  {
    id: 'picoctf-gym',
    name: 'picoGym',
    platform: 'picoCTF',
    category: 'Mixed',
    difficulty: 'Beginner',
    url: 'https://play.picoctf.org/practice',
    summary: "Carnegie Mellon's always-open practice set — reversing, pwn, crypto, web, forensics. Great for beginners.",
  },
  {
    id: 'nightmare-guyinatuxedo',
    name: 'Nightmare (guyinatuxedo)',
    platform: 'GitHub',
    category: 'Pwn',
    difficulty: 'Intermediate',
    url: 'https://guyinatuxedo.github.io/',
    summary: 'A free, walkthrough-driven binary-exploitation course built from real CTF pwn challenges.',
  },
  {
    id: 'crackmes-one',
    name: 'crackmes.one',
    platform: 'crackmes.one',
    category: 'Reversing',
    difficulty: 'Beginner',
    url: 'https://crackmes.one/',
    summary: 'A huge archive of community reverse-engineering puzzles, graded by difficulty. Download and crack.',
  },
  {
    id: 'microcorruption',
    name: 'Microcorruption',
    platform: 'Matasano / NCC',
    category: 'Reversing',
    difficulty: 'Intermediate',
    url: 'https://microcorruption.com/',
    summary: 'Browser-based embedded (MSP430) CTF. Defeat a lock firmware in a real debugger — no setup.',
  },

  // ---- Crypto ----
  {
    id: 'cryptohack',
    name: 'CryptoHack',
    platform: 'CryptoHack',
    category: 'Crypto',
    difficulty: 'Intermediate',
    url: 'https://cryptohack.org/',
    summary: 'Modern cryptography through fun, hands-on challenges. Free account, great for maths-y breaks.',
  },

  // ---- Full-box / VM practice ----
  {
    id: 'hackmyvm',
    name: 'HackMyVM',
    platform: 'HackMyVM',
    category: 'Boot2Root',
    difficulty: 'Intermediate',
    url: 'https://hackmyvm.eu/',
    summary: 'Free downloadable boot2root VMs with a scoreboard. The exact "learn and practice" model you wanted.',
  },
  {
    id: 'vulnhub',
    name: 'VulnHub',
    platform: 'VulnHub',
    category: 'Boot2Root',
    difficulty: 'Intermediate',
    url: 'https://www.vulnhub.com/',
    summary: 'A long-running library of free vulnerable VM images to download and root offline, at your pace.',
  },
  {
    id: 'tryhackme',
    name: 'TryHackMe',
    platform: 'TryHackMe',
    category: 'Mixed',
    difficulty: 'Beginner',
    url: 'https://tryhackme.com/',
    summary: 'Guided rooms and learning paths in-browser. Many rooms are free; a good structured on-ramp.',
  },

  // ---- Bug bounty / CVE practice ----
  {
    id: 'exploit-db',
    name: 'Exploit-DB',
    platform: 'OffSec',
    category: 'CVE',
    difficulty: 'Advanced',
    url: 'https://www.exploit-db.com/',
    summary: 'Archive of public exploits and PoCs. Study real CVEs, then reproduce them in your own lab.',
  },
  {
    id: 'owasp-juice-shop',
    name: 'OWASP Juice Shop',
    platform: 'OWASP',
    category: 'Web',
    difficulty: 'Beginner',
    url: 'https://owasp.org/www-project-juice-shop/',
    summary: 'The most complete intentionally-insecure web app. Run it yourself and work the challenge board.',
  },
];
