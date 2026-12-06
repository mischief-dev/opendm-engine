#!/usr/bin/env node
/**
 * Generate static HTML pages for the OpenDM Rules Engine into an assembled _site directory:
 *   - _site/cards/index.html               (hub page)
 *   - _site/cards/<type>/index.html        (25 type index pages)
 *   - _site/cards/<type>/<slug>/index.html (2,029 card pages)
 *
 * Uses the vendored markdown-it build with html: false (matching the explorer CSP policy).
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import markdownit from "../web/vendor/markdown-it/markdown-it.esm.min.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");

const SITE_ORIGIN = "https://engine.opendm.dev";
const OG_IMAGE = `${SITE_ORIGIN}/og-engine.png`;
const OG_IMAGE_ALT = "OpenDM Rules Engine: the SRD 5.2 catalog";
const CSP =
  "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'self'; form-action 'none'; upgrade-insecure-requests";
const ATTRIBUTION =
  "This work includes material from the System Reference Document 5.2 (“SRD 5.2”) by Wizards of the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2 is licensed under the Creative Commons Attribution 4.0 International License, available at https://creativecommons.org/licenses/by/4.0/legalcode.";
const CREDIT_TEXT = `${ATTRIBUTION} Reformatted and cross-linked by Mischief Dev LLC.`;

export const TYPE_META = {
  "ability-scores": { label: "Ability score", plural: "Ability scores", noun: "ability score", articleSection: "Ability scores" },
  "alignments": { label: "Alignment", plural: "Alignments", noun: "alignment", articleSection: "Alignments" },
  "backgrounds": { label: "Background", plural: "Backgrounds", noun: "background", articleSection: "Backgrounds" },
  "classes": { label: "Class", plural: "Classes", noun: "class", articleSection: "Classes" },
  "conditions": { label: "Condition", plural: "Conditions", noun: "condition", articleSection: "Conditions" },
  "damage-types": { label: "Damage type", plural: "Damage types", noun: "damage type", articleSection: "Damage types" },
  "equipment": { label: "Equipment", plural: "Equipment", noun: "equipment entry", articleSection: "Equipment" },
  "equipment-categories": { label: "Equipment category", plural: "Equipment categories", noun: "equipment category", articleSection: "Equipment categories" },
  "feats": { label: "Feat", plural: "Feats", noun: "feat", articleSection: "Feats" },
  "features": { label: "Class feature", plural: "Class features", noun: "class feature", articleSection: "Class features" },
  "languages": { label: "Language", plural: "Languages", noun: "language", articleSection: "Languages" },
  "levels": { label: "Class level", plural: "Class levels", noun: "class level", articleSection: "Class levels" },
  "magic-items": { label: "Magic item", plural: "Magic items", noun: "magic item", articleSection: "Magic items" },
  "magic-schools": { label: "Magic school", plural: "Magic schools", noun: "magic school", articleSection: "Magic schools" },
  "monsters": { label: "Monster", plural: "Monsters", noun: "monster stat block", articleSection: "Monsters" },
  "poisons": { label: "Poison", plural: "Poisons", noun: "poison", articleSection: "Poisons" },
  "proficiencies": { label: "Proficiency", plural: "Proficiencies", noun: "proficiency", articleSection: "Proficiencies" },
  "skills": { label: "Skill", plural: "Skills", noun: "skill", articleSection: "Skills" },
  "species": { label: "Species", plural: "Species", noun: "species", articleSection: "Species" },
  "spells": { label: "Spell", plural: "Spells", noun: "spell", articleSection: "Spells" },
  "subclasses": { label: "Subclass", plural: "Subclasses", noun: "subclass", articleSection: "Subclasses" },
  "subspecies": { label: "Subspecies", plural: "Subspecies", noun: "subspecies", articleSection: "Subspecies" },
  "traits": { label: "Species trait", plural: "Species traits", noun: "species trait", articleSection: "Species traits" },
  "weapon-mastery-properties": { label: "Weapon mastery", plural: "Weapon masteries", noun: "weapon mastery", articleSection: "Weapon masteries" },
  "weapon-properties": { label: "Weapon property", plural: "Weapon properties", noun: "weapon property", articleSection: "Weapon properties" },
};

function escHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function safeJsonLd(obj) {
  return JSON.stringify(obj).replaceAll("<", "\\u003c");
}

function capFirst(str) {
  return str ? str[0].toUpperCase() + str.slice(1) : str;
}

function parseFrontmatter(raw) {
  const match = raw.match(/^---\n([\s\S]*?)\n---\n([\s\S]*)$/);
  if (!match) {
    throw new Error("Missing YAML frontmatter");
  }
  const fmText = match[1];
  const body = match[2];
  const fm = { refs: [] };
  let inRefs = false;
  for (const line of fmText.split("\n")) {
    if (inRefs && line.startsWith("  - ")) {
      fm.refs.push(line.slice(4).trim());
      continue;
    }
    inRefs = false;
    if (line === "refs:") {
      inRefs = true;
      continue;
    }
    if (line === "refs: []") {
      fm.refs = [];
      continue;
    }
    const idx = line.indexOf(":");
    if (idx === -1) continue;
    const key = line.slice(0, idx).trim();
    let val = line.slice(idx + 1).trim();
    if (val.startsWith('"') && val.endsWith('"')) {
      val = JSON.parse(val);
    }
    fm[key] = val;
  }
  return { fm, body };
}

function stripCardChrome(body) {
  let out = body.replace(/\r\n/g, "\n");
  // Drop the leading '# Name (`type:slug`)' line (page renders <h1>{Name}</h1>).
  out = out.replace(/^# [^\n]*\n?/, "");
  // Drop the standalone .md CC-BY attribution footer (page renders it in <footer>).
  out = out.replace(/\n*---\nThis work includes material from the System Reference Document 5\.2[\s\S]*$/, "");
  return out.trim();
}

export function buildCardTitle(name, label) {
  const full = `${name}: SRD 5.2 ${label} | OpenDM Rules Engine`;
  if (full.length <= 60) return full;
  const shortBrand = `${name}: SRD 5.2 ${label} | OpenDM`;
  if (shortBrand.length <= 60) return shortBrand;
  const suffix = `: SRD 5.2 ${label} | OpenDM`;
  const maxName = 60 - suffix.length - 1; // 1 char for '…'
  if (maxName <= 3) {
    return `${name.slice(0, Math.max(1, maxName))}…${suffix}`;
  }
  let cut = name.slice(0, maxName);
  const lastSpace = cut.lastIndexOf(" ");
  if (lastSpace > 4) {
    cut = cut.slice(0, lastSpace);
  }
  cut = cut.replace(/[,;:\-\s]+$/, "");
  return `${cut}…${suffix}`;
}

function truncateSummarySafe(summary, maxLen) {
  if (summary.length <= maxLen) return summary;
  // Walk backwards from maxLen to find a word boundary not inside parentheses or a number.
  let limit = maxLen;
  while (limit > 0) {
    let candidate = summary.slice(0, limit);
    // If we cut right in the middle of a word or digit, back up to the last whitespace or semicolon/comma.
    if (limit < summary.length && /[\w\d/.-]/.test(summary[limit]) && /[\w\d/.-]/.test(summary[limit - 1])) {
      const m = candidate.match(/^(.*?)[\s;,]+[^\s;,]*$/);
      candidate = m ? m[1] : candidate.slice(0, -1);
    }
    // Never leave an unclosed parenthesis.
    const openIdx = candidate.lastIndexOf("(");
    const closeIdx = candidate.lastIndexOf(")");
    if (openIdx > closeIdx) {
      candidate = candidate.slice(0, openIdx);
    }
    candidate = candidate.replace(/[\s,;:\-–—]+$/, "");
    // Ensure we didn't end mid-number (e.g. "CR 1" cut from "CR 1/4" or "150" cut from "150 feet").
    if (candidate.length <= maxLen && candidate.length > 0) {
      return candidate;
    }
    limit -= 1;
  }
  return "";
}

export function buildCardDescription(name, summary, noun) {
  const cleanSummary = (summary || "").trim().replace(/\.$/, "");
  if (!cleanSummary) {
    return `${name}, ${noun} from the SRD 5.2.`;
  }
  const suffix = `. ${capFirst(noun)} from the SRD 5.2, with cross-references and a Markdown version.`;
  const prefix = `${name}: `;
  const full = `${prefix}${cleanSummary}${suffix}`;
  if (full.length <= 155) return full;

  const budget = 155 - prefix.length - suffix.length;
  if (budget >= 8) {
    const truncated = truncateSummarySafe(cleanSummary, budget);
    if (truncated) {
      return `${prefix}${truncated}${suffix}`;
    }
  }
  const fallback = `${name}, ${noun} from the SRD 5.2.`;
  return fallback.length <= 155 ? fallback : `${fallback.slice(0, 154)}…`;
}

function buildKeywords(type, name, label, summary) {
  const kw = ["SRD 5.2", label, name];
  if (type === "spells" && summary) {
    const parts = summary.split(";").map((s) => s.trim()).filter(Boolean);
    const last = parts[parts.length - 1] || "";
    // Spell summaries end with comma-separated class names, e.g. "Sorcerer, Wizard"
    const classNames = last.split(",").map((s) => s.trim()).filter(Boolean);
    const knownClasses = new Set([
      "Barbarian", "Bard", "Cleric", "Druid", "Fighter", "Monk",
      "Paladin", "Ranger", "Rogue", "Sorcerer", "Warlock", "Wizard",
    ]);
    for (const cls of classNames) {
      if (knownClasses.has(cls) && !kw.includes(cls)) {
        kw.push(cls);
      }
    }
  } else if (type === "monsters" && summary) {
    const m = summary.match(/\bCR\s+([0-9]+(?:\/[0-9]+)?)/);
    if (m) {
      kw.push(`CR ${m[1]}`);
    }
  }
  return kw;
}

function renderShell({ title, description, canonical, ogType, alternateMd, jsonLd, bodyHtml }) {
  const altLink = alternateMd
    ? `\n  <link rel="alternate" type="text/markdown" href="${escHtml(alternateMd)}">`
    : "";
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="${CSP}">
  <title>${escHtml(title)}</title>
  <meta name="description" content="${escHtml(description)}">
  <link rel="canonical" href="${escHtml(canonical)}">${altLink}
  <meta name="robots" content="index,follow,max-image-preview:large">
  <meta property="og:type" content="${escHtml(ogType)}">
  <meta property="og:site_name" content="OpenDM Rules Engine">
  <meta property="og:url" content="${escHtml(canonical)}">
  <meta property="og:title" content="${escHtml(title)}">
  <meta property="og:description" content="${escHtml(description)}">
  <meta property="og:image" content="${OG_IMAGE}">
  <meta property="og:image:alt" content="${OG_IMAGE_ALT}">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="${escHtml(title)}">
  <meta name="twitter:description" content="${escHtml(description)}">
  <meta name="twitter:image" content="${OG_IMAGE}">
  <link rel="icon" href="data:,">
  <link rel="stylesheet" href="/explorer/styles.css">
  <link rel="stylesheet" href="/cards/cards.css">
  <script type="application/ld+json">${safeJsonLd(jsonLd)}</script>
</head>
<body>
  <a class="skip" href="#main">Skip to content</a>
  <header class="site-header">
    <div class="in">
      <a class="brand" href="/">
        <svg class="mark" width="30" height="30" viewBox="0 0 32 32" aria-hidden="true">
          <rect class="mark-back" x="7" y="2" width="22" height="22" rx="5"></rect>
          <rect class="mark-front" x="2" y="8" width="22" height="22" rx="5"></rect>
          <path class="mark-lines" d="M8 15h10M8 19h7M8 23h9"></path>
        </svg>
        <span class="name">OpenDM Rules Engine</span>
        <span class="badge-srd">Built on the SRD 5.2</span>
      </a>
      <nav class="nav" aria-label="Main">
        <a href="/cards/" aria-current="page"><span class="long">Cards</span><span class="short">Cards</span></a>
        <a href="/explorer/"><span class="long">Explorer</span><span class="short">Explorer</span></a>
      </nav>
      <a class="ext" href="https://github.com/mischief-dev/opendm-engine">Source on GitHub<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M4 2h6v6M10 2 3 9" stroke-width="1.6"></path></svg></a>
    </div>
  </header>

  <main id="main" tabindex="-1" class="wrap cards-main">
${bodyHtml}
  </main>

  <footer class="footer">
    <div class="in">
      <p class="card-attr">${escHtml(ATTRIBUTION).replace("https://www.dndbeyond.com/srd", '<a href="https://www.dndbeyond.com/srd">https://www.dndbeyond.com/srd</a>').replace("https://creativecommons.org/licenses/by/4.0/legalcode", '<a href="https://creativecommons.org/licenses/by/4.0/legalcode">https://creativecommons.org/licenses/by/4.0/legalcode</a>')}</p>
      <div class="legal">
        <span>Not affiliated with or endorsed by Wizards of the Coast.</span>
        <span>Reformatted and cross-linked by Mischief Dev LLC.</span>
        <span>No accounts, cookies, analytics or third-party requests.</span>
      </div>
    </div>
  </footer>
</body>
</html>
`;
}

function writePage(filePath, html) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, html, "utf8");
}

export function renderAllPages(repoRoot, siteDir) {
  const manifest = JSON.parse(fs.readFileSync(path.join(repoRoot, "dist/manifest.json"), "utf8"));
  const coveragePath = path.join(repoRoot, "dist/web/rules-coverage.json");
  const coverageMap = new Map();
  if (fs.existsSync(coveragePath)) {
    const cov = JSON.parse(fs.readFileSync(coveragePath, "utf8"));
    for (const entries of Object.values(cov.entities || {})) {
      for (const item of entries) {
        coverageMap.set(item.id, item);
      }
    }
  }

  const cardsRoot = path.join(repoRoot, "dist/cards");
  const allCards = new Map(); // id -> { id, type, slug, name, summary, refs, bodyMd }
  const byType = new Map();

  for (const rt of manifest.resource_types) {
    const type = rt.type;
    if (!TYPE_META[type]) {
      throw new Error(`Unknown resource type in manifest: ${type}`);
    }
    const dir = path.join(cardsRoot, type);
    const files = fs.readdirSync(dir).filter((f) => f.endsWith(".md")).sort();
    const list = [];
    for (const file of files) {
      const slug = file.slice(0, -3);
      const raw = fs.readFileSync(path.join(dir, file), "utf8");
      const { fm, body } = parseFrontmatter(raw);
      const id = fm.id || `${type}:${slug}`;
      const card = {
        id,
        type,
        slug,
        name: fm.name || slug,
        summary: fm.summary || "",
        refs: Array.isArray(fm.refs) ? fm.refs : [],
        bodyMd: stripCardChrome(body),
      };
      allCards.set(id, card);
      list.push(card);
    }
    list.sort((a, b) => a.name.localeCompare(b.name, "en") || a.slug.localeCompare(b.slug, "en"));
    byType.set(type, list);
  }

  const md = markdownit({ html: false, linkify: false, typographer: false });
  const seenTitles = new Map();
  const seenDescs = new Map();
  let pageCount = 0;

  function recordUniq(url, title, desc) {
    if (seenTitles.has(title)) {
      throw new Error(`Duplicate <title> "${title}" on ${url} and ${seenTitles.get(title)}`);
    }
    seenTitles.set(title, url);
    if (desc.length > 155) {
      throw new Error(`Description > 155 chars (${desc.length}) on ${url}: ${desc}`);
    }
    if (seenDescs.has(desc)) {
      throw new Error(`Duplicate description "${desc}" on ${url} and ${seenDescs.get(desc)}`);
    }
    seenDescs.set(desc, url);
  }

  // Precompute disambiguated display titles for any same-type duplicate names
  // (e.g., 12 classes sharing "Ability Score Improvement" or "Extra Attack").
  const titleNameById = new Map();
  for (const [, list] of byType) {
    const groups = new Map();
    for (const c of list) {
      const arr = groups.get(c.name) || [];
      arr.push(c);
      groups.set(c.name, arr);
    }
    for (const [name, arr] of groups) {
      if (arr.length === 1) {
        titleNameById.set(arr[0].id, name);
        continue;
      }
      // Try short qualifier from summary (e.g. "Barbarian" from "Barbarian L4 feature: ...", "Dragonborn" from "Dragonborn trait: ...")
      const shortQuals = arr.map((c) => {
        const m = c.summary.match(/^([A-Za-z][A-Za-z '-]*?)(?:\s+L\d+)?\s+(?:feature|trait):/);
        return m ? m[1].trim() : c.slug;
      });
      const shortUnique = new Set(shortQuals).size === arr.length;
      for (let i = 0; i < arr.length; i++) {
        const c = arr[i];
        let qual = shortQuals[i];
        if (!shortUnique) {
          const m = c.summary.match(/^([A-Za-z][A-Za-z '-]*?\s+L\d+)\s+feature:/);
          qual = m ? m[1].trim() : c.slug;
        }
        titleNameById.set(c.id, `${qual} ${name}`);
      }
    }
  }

  // 1. Render all 2,029 card pages
  for (const rt of manifest.resource_types) {
    const type = rt.type;
    const meta = TYPE_META[type];
    for (const card of byType.get(type)) {
      const canonical = `${SITE_ORIGIN}/cards/${type}/${card.slug}/`;
      const mdUrl = `${SITE_ORIGIN}/dist/cards/${type}/${card.slug}.md`;

      // Rewrite relative ../<type>/<slug>.md links to /cards/<type>/<slug>/
      const rewrittenMd = card.bodyMd.replace(/\]\(\.\.\/([a-z0-9-]+)\/([a-z0-9-]+)\.md\)/g, (_m, targetType, targetSlug) => {
        const targetId = `${targetType}:${targetSlug}`;
        if (!allCards.has(targetId)) {
          throw new Error(`Dangling card link in ${card.id}: ../${targetType}/${targetSlug}.md`);
        }
        return `](/cards/${targetType}/${targetSlug}/)`;
      });
      if (/\]\([^)]*\.md\)/.test(rewrittenMd)) {
        throw new Error(`Unrewritten .md link remains in card body of ${card.id}`);
      }

      const renderedBody = md.render(rewrittenMd);
      const displayTitleName = titleNameById.get(card.id) || card.name;
      let title = buildCardTitle(displayTitleName, meta.label);
      if (seenTitles.has(title)) {
        title = buildCardTitle(`${card.slug}`, meta.label);
      }
      let description = buildCardDescription(card.name, card.summary, meta.noun);
      // Disambiguate rare same-type duplicate descriptions using disambiguated name
      if (seenDescs.has(description)) {
        description = buildCardDescription(displayTitleName, card.summary, meta.noun);
      }
      if (seenDescs.has(description)) {
        description = buildCardDescription(`${card.name} (${card.slug})`, card.summary, meta.noun);
      }
      recordUniq(canonical, title, description);

      // Related entries (deduped)
      const relSeen = new Set();
      const relItems = [];
      for (const refId of card.refs) {
        if (relSeen.has(refId)) continue;
        relSeen.add(refId);
        const target = allCards.get(refId);
        if (!target) {
          throw new Error(`Dangling frontmatter ref in ${card.id}: ${refId}`);
        }
        const tMeta = TYPE_META[target.type];
        relItems.push(
          `      <li><a href="/cards/${target.type}/${target.slug}/">${escHtml(target.name)}</a> <span class="related-type">${escHtml(tMeta.label)}</span></li>`
        );
      }
      const relatedHtml = relItems.length
        ? `\n    <section class="card-section" aria-labelledby="h-related">\n      <h2 id="h-related">Related entries</h2>\n      <ul class="related-list">\n${relItems.join("\n")}\n      </ul>\n    </section>`
        : "";

      // Rules engine support (only if present in rules-coverage.json)
      const cov = coverageMap.get(card.id);
      let covHtml = "";
      if (cov) {
        const unmodeled = Array.isArray(cov.unmodeled_clauses) && cov.unmodeled_clauses.length
          ? ` Not modeled in the engine: ${escHtml(cov.unmodeled_clauses.join(", "))}.`
          : "";
        covHtml = `\n    <section class="card-section" aria-labelledby="h-engine">\n      <h2 id="h-engine">Rules engine support</h2>\n      <p class="coverage-box">Engine coverage: <strong>${escHtml(cov.coverage)}</strong>.${unmodeled}</p>\n    </section>`;
      }

      const bodyHtml = `    <nav class="breadcrumbs" aria-label="Breadcrumb">
      <a href="/">OpenDM Rules Engine</a><span class="sep" aria-hidden="true">/</span>
      <a href="/cards/">Cards</a><span class="sep" aria-hidden="true">/</span>
      <a href="/cards/${type}/">${escHtml(meta.plural)}</a><span class="sep" aria-hidden="true">/</span>
      <span aria-current="page">${escHtml(card.name)}</span>
    </nav>
    <header class="card-header">
      <h1>${escHtml(card.name)}</h1>
      ${card.summary ? `<p class="summary">${escHtml(card.summary)}</p>` : ""}
    </header>
    <article class="card-article">
${renderedBody.trim()}
    </article>${relatedHtml}${covHtml}
    <section class="card-section" aria-labelledby="h-agents">
      <h2 id="h-agents">For agents</h2>
      <ul class="agents-list">
        <li>Markdown version: <a href="/dist/cards/${type}/${card.slug}.md">${escHtml(mdUrl)}</a></li>
        <li>Command line: <code>./bin/srd get ${escHtml(card.id)} --depth 1</code></li>
        <li>Source: <a href="https://github.com/mischief-dev/opendm-engine">https://github.com/mischief-dev/opendm-engine</a></li>
      </ul>
    </section>`;

      const jsonLd = {
        "@context": "https://schema.org",
        "@graph": [
          {
            "@type": "Article",
            "@id": `${canonical}#article`,
            headline: card.name,
            description: card.summary || description,
            url: canonical,
            mainEntityOfPage: canonical,
            inLanguage: "en",
            articleSection: meta.articleSection,
            keywords: buildKeywords(type, card.name, meta.label, card.summary),
            about: {
              "@type": "Thing",
              name: card.name,
              description: card.summary || description,
            },
            license: "https://creativecommons.org/licenses/by/4.0/",
            isAccessibleForFree: true,
            creditText: CREDIT_TEXT,
            isBasedOn: {
              "@type": "CreativeWork",
              name: "System Reference Document 5.2",
              url: "https://www.dndbeyond.com/srd",
              author: { "@type": "Organization", name: "Wizards of the Coast LLC" },
              license: "https://creativecommons.org/licenses/by/4.0/",
            },
            author: { "@id": "https://www.mischief.dev/#organization" },
            publisher: { "@id": "https://www.mischief.dev/#organization" },
            isPartOf: { "@id": "https://engine.opendm.dev/#dataset" },
            encoding: {
              "@type": "MediaObject",
              encodingFormat: "text/markdown",
              contentUrl: mdUrl,
            },
          },
          {
            "@type": "BreadcrumbList",
            itemListElement: [
              { "@type": "ListItem", position: 1, name: "OpenDM Rules Engine", item: `${SITE_ORIGIN}/` },
              { "@type": "ListItem", position: 2, name: "Cards", item: `${SITE_ORIGIN}/cards/` },
              { "@type": "ListItem", position: 3, name: meta.plural, item: `${SITE_ORIGIN}/cards/${type}/` },
              { "@type": "ListItem", position: 4, name: card.name, item: canonical },
            ],
          },
        ],
      };

      const html = renderShell({
        title,
        description,
        canonical,
        ogType: "article",
        alternateMd: mdUrl,
        jsonLd,
        bodyHtml,
      });
      writePage(path.join(siteDir, "cards", type, card.slug, "index.html"), html);
      pageCount += 1;
    }
  }

  // 2. Render 25 type index pages
  for (const rt of manifest.resource_types) {
    const type = rt.type;
    const meta = TYPE_META[type];
    const list = byType.get(type);
    const canonical = `${SITE_ORIGIN}/cards/${type}/`;
    const title = `${meta.plural}: SRD 5.2 | OpenDM Rules Engine`;
    const description = `All ${list.length} SRD 5.2 ${meta.plural.toLowerCase()}, each with a web page and a Markdown card. OpenDM Rules Engine.`;
    recordUniq(canonical, title, description);

    const itemsHtml = list
      .map((c) => {
        const sum = c.summary ? `: <span class="entry-summary">${escHtml(c.summary)}</span>` : "";
        return `      <li><a href="/cards/${type}/${c.slug}/">${escHtml(c.name)}</a>${sum}</li>`;
      })
      .join("\n");

    const bodyHtml = `    <nav class="breadcrumbs" aria-label="Breadcrumb">
      <a href="/">OpenDM Rules Engine</a><span class="sep" aria-hidden="true">/</span>
      <a href="/cards/">Cards</a><span class="sep" aria-hidden="true">/</span>
      <span aria-current="page">${escHtml(meta.plural)}</span>
    </nav>
    <header class="card-header">
      <h1>${escHtml(meta.plural)}</h1>
      <p class="summary">${list.length} SRD 5.2 ${escHtml(meta.plural.toLowerCase())}. Each links to its page and its Markdown card.</p>
    </header>
    <ul class="entry-list">
${itemsHtml}
    </ul>`;

    const jsonLd = {
      "@context": "https://schema.org",
      "@graph": [
        {
          "@type": "CollectionPage",
          "@id": `${canonical}#collection`,
          name: meta.plural,
          description,
          url: canonical,
          inLanguage: "en",
          isPartOf: { "@id": "https://engine.opendm.dev/#dataset" },
          license: "https://creativecommons.org/licenses/by/4.0/",
          isAccessibleForFree: true,
          creditText: CREDIT_TEXT,
          isBasedOn: {
            "@type": "CreativeWork",
            name: "System Reference Document 5.2",
            url: "https://www.dndbeyond.com/srd",
            author: { "@type": "Organization", name: "Wizards of the Coast LLC" },
            license: "https://creativecommons.org/licenses/by/4.0/",
          },
          mainEntity: {
            "@type": "ItemList",
            numberOfItems: list.length,
            itemListElement: list.map((c, i) => ({
              "@type": "ListItem",
              position: i + 1,
              url: `${SITE_ORIGIN}/cards/${type}/${c.slug}/`,
              name: c.name,
            })),
          },
        },
        {
          "@type": "BreadcrumbList",
          itemListElement: [
            { "@type": "ListItem", position: 1, name: "OpenDM Rules Engine", item: `${SITE_ORIGIN}/` },
            { "@type": "ListItem", position: 2, name: "Cards", item: `${SITE_ORIGIN}/cards/` },
            { "@type": "ListItem", position: 3, name: meta.plural, item: canonical },
          ],
        },
      ],
    };

    const html = renderShell({
      title,
      description,
      canonical,
      ogType: "website",
      alternateMd: null,
      jsonLd,
      bodyHtml,
    });
    writePage(path.join(siteDir, "cards", type, "index.html"), html);
    pageCount += 1;
  }

  // 3. Render hub page (/cards/index.html)
  {
    const canonical = `${SITE_ORIGIN}/cards/`;
    const totalN = manifest.counts.entities.toLocaleString("en-US");
    const totalT = manifest.resource_types.length;
    const title = "SRD 5.2 cards | OpenDM Rules Engine";
    const description = `${totalN} SRD 5.2 entries across ${totalT} types as web pages and Markdown cards, with cross-references. OpenDM Rules Engine.`;
    recordUniq(canonical, title, description);

    const typeItemsHtml = manifest.resource_types
      .map((rt) => {
        const meta = TYPE_META[rt.type];
        return `      <li><a class="type-card" href="/cards/${rt.type}/"><span class="type-name">${escHtml(meta.plural)}</span><span class="type-count">${rt.count}</span></a></li>`;
      })
      .join("\n");

    const bodyHtml = `    <nav class="breadcrumbs" aria-label="Breadcrumb">
      <a href="/">OpenDM Rules Engine</a><span class="sep" aria-hidden="true">/</span>
      <span aria-current="page">Cards</span>
    </nav>
    <header class="card-header">
      <h1>SRD 5.2 cards</h1>
      <p class="summary">${totalN} entries in ${totalT} types, as web pages and Markdown.</p>
    </header>
    <ul class="type-grid">
${typeItemsHtml}
    </ul>`;

    const jsonLd = {
      "@context": "https://schema.org",
      "@graph": [
        {
          "@type": "CollectionPage",
          "@id": `${canonical}#collection`,
          name: "SRD 5.2 cards",
          description,
          url: canonical,
          inLanguage: "en",
          isPartOf: { "@id": "https://engine.opendm.dev/#dataset" },
          license: "https://creativecommons.org/licenses/by/4.0/",
          isAccessibleForFree: true,
          creditText: CREDIT_TEXT,
          isBasedOn: {
            "@type": "CreativeWork",
            name: "System Reference Document 5.2",
            url: "https://www.dndbeyond.com/srd",
            author: { "@type": "Organization", name: "Wizards of the Coast LLC" },
            license: "https://creativecommons.org/licenses/by/4.0/",
          },
          mainEntity: {
            "@type": "ItemList",
            numberOfItems: totalT,
            itemListElement: manifest.resource_types.map((rt, i) => ({
              "@type": "ListItem",
              position: i + 1,
              url: `${SITE_ORIGIN}/cards/${rt.type}/`,
              name: TYPE_META[rt.type].plural,
            })),
          },
        },
        {
          "@type": "BreadcrumbList",
          itemListElement: [
            { "@type": "ListItem", position: 1, name: "OpenDM Rules Engine", item: `${SITE_ORIGIN}/` },
            { "@type": "ListItem", position: 2, name: "Cards", item: canonical },
          ],
        },
      ],
    };

    const html = renderShell({
      title,
      description,
      canonical,
      ogType: "website",
      alternateMd: `${SITE_ORIGIN}/dist/cards/INDEX.md`,
      jsonLd,
      bodyHtml,
    });
    writePage(path.join(siteDir, "cards", "index.html"), html);
    pageCount += 1;
  }

  return pageCount;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const siteDir = path.resolve(process.argv[2] || path.join(REPO_ROOT, "_site"));
  const count = renderAllPages(REPO_ROOT, siteDir);
  console.log(`rendered ${count} static HTML pages into ${siteDir}`);
}
