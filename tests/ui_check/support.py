"""A small Next.js + Tailwind repository modelled on Bookreader-Web, for the UI check tests.

What makes it a good test bed is what made the real 404 story go wrong: a custom palette with a
few shadcn colours that point at CSS variables nobody declares, radii that do too, pages that are
all wrapped in ``Layout`` except the 404 page, and a navigation bar that builds a link as a
``Button`` around an ``<a>``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

TAILWIND = """\
/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: ['class'],
  content: ['./pages/**/*.{js,jsx}', './components/**/*.{js,jsx}'],
  theme: {
    extend: {
      colors: {
        primary: {
          1: '#FCF3E9',
          4: '#775D3C',
          6: '#544738',
          DEFAULT: 'hsl(var(--primary))',
        },
        neutral: { 3: '#C2C2C2', DEFAULT: '#ffffff' },
        border: 'hsl(var(--border))',
      },
      borderRadius: {
        lg: 'var(--radius)',
        sm: 'calc(var(--radius) - 4px)',
      },
      boxShadow: { xl: '0px 4px 8px 4px rgba(0, 0, 0, 0.10)' },
    },
  },
  plugins: [require('tailwindcss-animate')],
};
"""
GLOBALS = """\
@tailwind base;
@tailwind components;
@tailwind utilities;

body {
  @apply bg-primary-1;
}
"""
BUTTON = """\
import React from 'react';

const Button = ({ children }) => {
  return (
    <button
      type="button"
      className="px-4 py-2 font-semibold rounded-full bg-primary-4 text-neutral hover:bg-primary-6"
    >
      {children}
    </button>
  );
};

export default Button;
"""
LAYOUT = """\
import React from 'react';
import NavBar from './nav-bar';

const Layout = ({ children }) => {
  return (
    <div className="flex flex-col h-screen">
      <NavBar />
      <div className="flex-1 overflow-y-auto">{children}</div>
    </div>
  );
};

export default Layout;
"""
NAV_BAR = """\
import React from 'react';
import Link from 'next/link';
import Button from './button';

const NavBar = () => {
  return (
    <nav className="flex items-center justify-between px-4 py-2 bg-primary-1 shadow-xl">
      <Link href="/" className="text-primary-6 hover:underline">
        Bookreader
      </Link>
      <Button>
        <a href="https://example.org/donate">Donate</a>
      </Button>
    </nav>
  );
};

export default NavBar;
"""
INDEX = """\
import React from 'react';
import Layout from '@/components/layout';

const Home = () => {
  return (
    <Layout>
      <div className="w-full max-w-3xl px-4 py-2 m-auto text-primary-6">
        <h1 className="py-4 text-xl font-semibold md:text-2xl">Select desired book</h1>
        <p className="text-sm">Pick one.</p>
      </div>
    </Layout>
  );
};

export default Home;
"""
ABOUT = """\
import React from 'react';
import Layout from '@/components/layout';

const About = () => {
  return (
    <Layout>
      <div className="w-full max-w-3xl px-4 py-2 m-auto text-primary-6">
        <h1 className="py-4 text-xl font-semibold md:text-2xl">About the Bookreader</h1>
        <p className="text-sm">The life of the Prophet.</p>
      </div>
    </Layout>
  );
};

export default About;
"""
BOOK = """\
import React from 'react';
import Layout from '@/components/layout';

const Book = () => {
  return (
    <div>
      <Layout>
        <div className="w-full max-w-3xl px-4 py-2 m-auto text-primary-6">
          <h1 className="py-4 text-xl font-semibold md:text-2xl">Book</h1>
        </div>
      </Layout>
    </div>
  );
};

export default Book;
"""
NOT_FOUND = """\
import React from 'react';

const Custom404 = () => {
  return (
    <div className="flex flex-col items-center justify-center w-screen h-screen gap-4">
      <div className="text-4xl font-bold">404</div>
      <div className="text-md">This page could not be found.</div>
    </div>
  );
};

export default Custom404;
"""

FILES = {
    "package.json": json.dumps(
        {
            "dependencies": {"next": "14", "react": "18", "react-dom": "18"},
            "devDependencies": {"tailwindcss": "3"},
        },
        indent=2,
    )
    + "\n",
    "tailwind.config.js": TAILWIND,
    "styles/globals.css": GLOBALS,
    "jsconfig.json": json.dumps({"compilerOptions": {"paths": {"@/*": ["./*"]}}}) + "\n",
    "components/button.jsx": BUTTON,
    "components/layout.jsx": LAYOUT,
    "components/nav-bar.jsx": NAV_BAR,
    "pages/index.jsx": INDEX,
    "pages/about.jsx": ABOUT,
    "pages/books/[bookId].jsx": BOOK,
    "pages/404.jsx": NOT_FOUND,
}


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return root


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.st",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def make_repo(root: Path) -> tuple[Path, str]:
    """The repository, committed; returns ``(root, base commit)``."""
    write(root, FILES)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return root, git(root, "rev-parse", "HEAD")
