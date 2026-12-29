#!/usr/bin/env python3
"""Build four CV variants from one profile, content model and PDF template.

Usage:
  build_cv.py --profile profile.json --out dist/cv --private-out ../简历

No output directory is cleared. HTML and PDF use the same ordered semantic
blocks; the public outputs contain only the two English variants.
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph
from reportlab.lib.utils import ImageReader
from PIL import Image
import pdfplumber
from pypdf import PdfReader

from build_site import SITE_URL, card_version, icon_links, icon_version, load_theme, text_card


HERE = Path(__file__).resolve().parent
# Noto Sans 2.015 (SIL OFL 1.1) is vendored so any machine and CI build identical
# English CVs. Chinese variants are private and use the macOS STHeiti SC faces.
FONTS = HERE / 'fonts'
SYSTEM_FONTS = Path('/System/Library/Fonts')
PAGE_W, PAGE_H = A4
LEFT = 44.0
RIGHT = 44.0
WIDTH = PAGE_W - LEFT - RIGHT
BOTTOM = 48.0
# Chinese CVs carry the customary ID photo (5:7, like a one-inch photo) at the top right;
# English CVs follow the international norm of no photo.
PHOTO_W, PHOTO_H = 60.0, 84.0
FONT_SOURCES: dict[str, dict[str, Any]] = {}
LINK_COLOR = ''  # set from theme.json in build()


def cv_palette() -> dict[str, str]:
    """The website's selected theme.json palette, on white paper for print: links take the
    accent; everything else is ink or grey."""
    theme = json.loads((HERE / 'theme.json').read_text(encoding='utf-8'))
    colours = theme['palettes'][theme['selected']]
    return {'paper': '#ffffff', 'ink': colours['ink'], 'muted': colours['muted'], 'wash': colours['wash'], 'link': colours['link']}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def clean_text(value: Any) -> str:
    # Keep typographic en dashes for ranges; normalise only invisible variants.
    return str(value).replace('\u2011', '-').replace('\u00a0', ' ')


def sep(zh: bool) -> str:
    """A compact middle dot; CJK faces draw U+00B7 full-width, so use the Latin face."""
    return '<font name="CVSans"> \u00b7 </font>' if zh else ' \u00b7 '


LATIN = re.compile(r'[!-~\u2013\u00d7](?:[ -~\u2013\u00d7]*[!-~\u2013\u00d7])?')


def latin_runs(markup: str) -> str:
    """Set Latin letters and digits inside a Chinese paragraph in the face the publication list uses."""
    out, bold, inside = [], 0, 0
    for part in re.split(r'(<[^>]+>)', markup):
        if part.startswith('<'):
            bold += (part == '<b>') - (part == '</b>')
            inside += part.startswith('<font') - (part == '</font>')
            out.append(part)
        elif inside:
            out.append(part)
        else:
            face = 'CVSansBold' if bold else 'CVSans'
            out.append(LATIN.sub(lambda run: f'<font name="{face}">{run[0]}</font>', part))
    return ''.join(out)


def esc(value: Any) -> str:
    return html.escape(clean_text(value), quote=True)


def sentence_text(value: Any, zh: bool) -> str:
    """Keep an English sentence's final two words together without changing its copy."""
    text = esc(value)
    return text if zh else re.sub(r' (?=\S+$)', '&nbsp;', text)


def link(label: str, url: str) -> str:
    if not url.startswith(('https://', 'mailto:')):
        raise ValueError(f'Unsupported CV URL: {url!r}')
    return f'<a href="{esc(url)}" color="{LINK_COLOR}">{esc(label)}</a>'


def strip_markup(value: str) -> str:
    return html.unescape(re.sub(r'<[^>]+>', '', value))


def chinese_period(value: str) -> str:
    """Translate date words only; all date values come from the profile."""
    if value == 'Current':
        return '当前'
    dash = r'\s*[–-]\s*'
    match = re.fullmatch(rf'Graduate research: (\d{{4}}){dash}present', value)
    if match:
        return f'研究生科研：{match[1]} 年至今'
    match = re.fullmatch(rf'([A-Za-z]{{3}}) (\d{{4}}){dash}present', value)
    if match:
        months = {m: str(i) for i, m in enumerate(['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], 1)}
        if match[1] not in months:
            raise ValueError(f'Unsupported appointment month: {value}')
        return f'{match[2]} 年 {months[match[1]]} 月至今'
    match = re.fullmatch(rf'(\d{{4}}){dash}present', value)
    if match:
        return f'{match[1]} 年至今'
    match = re.fullmatch(rf'(\d{{4}})(?:{dash}(\d{{4}}))?', value)
    if match:
        return f'{match[1]}–{match[2]}' if match[2] else match[1]
    raise ValueError(f'Untranslated profile date: {value}')


def validate_translations(profile: dict[str, Any], config: dict[str, Any]) -> None:
    for project in profile['projects']:
        if project['id'] in config['zh']['projects']:
            source = {k: project[k] for k in ['title', 'status', 'role', 'bullets']}
            actual = hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            if actual != config['translation_source_hashes'].get(project['id']):
                raise ValueError(f'Chinese translation requires review after English project changed: {project["id"]}')


def load_fonts(chinese: bool = True) -> None:
    fonts = {
        'CVSans': (FONTS / 'NotoSans-Regular.ttf', 0),
        'CVSansBold': (FONTS / 'NotoSans-Bold.ttf', 0),
        'CVSansItalic': (FONTS / 'NotoSans-Italic.ttf', 0),
    }
    if chinese:
        # Index 1 of each STHeiti collection is the Simplified Chinese (SC) face;
        # index 0 is Traditional Chinese (TC) and must not set Simplified text.
        fonts['CVChinese'] = (SYSTEM_FONTS / 'STHeiti Light.ttc', 1)
        fonts['CVChineseBold'] = (SYSTEM_FONTS / 'STHeiti Medium.ttc', 1)
    for name, (path, index) in fonts.items():
        if not path.is_file():
            raise FileNotFoundError(f'CV font unavailable: {path}')
        if name not in pdfmetrics.getRegisteredFontNames():
            font = TTFont(name, str(path), subfontIndex=index)
            face_name = font.face.name
            face_name = face_name.decode('latin-1', 'ignore') if isinstance(face_name, bytes) else str(face_name)
            if name.startswith('CVChinese') and 'SC-' not in face_name:
                raise ValueError(f'Expected a Simplified Chinese face for {name}, got {face_name!r}')
            pdfmetrics.registerFont(font)
        FONT_SOURCES[name] = {'filename': path.name, 'source': 'vendored (SIL OFL 1.1)' if path.is_relative_to(FONTS) else 'system font', 'subfont_index': index, 'sha256': sha256(path)}
    pdfmetrics.registerFontFamily('CVSans', normal='CVSans', bold='CVSansBold', italic='CVSansItalic', boldItalic='CVSansBold')
    if chinese:
        pdfmetrics.registerFontFamily('CVChinese', normal='CVChinese', bold='CVChineseBold', italic='CVChinese', boldItalic='CVChineseBold')


@dataclass
class Block:
    kind: str
    text: str = ''
    source: str = ''
    gap: float = 0
    meta: dict[str, Any] = field(default_factory=dict)


def pub_authors(pub: dict[str, Any], short: bool = False) -> str:
    authors = pub.get('authors', [])
    if isinstance(authors, str):
        text = authors
    else:
        values = []
        for a in authors:
            if isinstance(a, str):
                values.append(a)
            else:
                values.append(a.get('name') or a.get('display') or ' '.join(filter(None, [a.get('given'), a.get('family')])) )
        if short and len(values) > 4:
            values = values[:3] + ['et al.']
        text = ', '.join(values)
    escaped = esc(text)
    # Full author lists remain copyable; the candidate's name is emphasized.
    for name in ['Yuyuan Han', 'Han Yuyuan', 'Han, Yuyuan', 'Y. Han']:
        escaped = escaped.replace(esc(name), f'<b>{esc(name)}</b>')
    return escaped


def pub_reference(pub: dict[str, Any], short: bool = False) -> str:
    title = str(pub.get('title', '')).strip()
    if not title:
        raise ValueError(f'Publication has no title: {pub.get("id")}')
    authors = pub_authors(pub, short=short)
    venue = pub.get('venue') or pub.get('journal') or ''
    year = pub.get('year')
    if not authors or not year or not venue:
        raise ValueError(f'Publication lacks authors, venue or year: {pub.get("id")}')
    target = publication_url(pub)
    # Regular-weight titles let the bold own name lead each entry (Finn, Glassman).
    pieces = [authors + '.', f'{link(title, target)}.']
    details = f'<i>{esc(venue)}</i>'
    volume = pub.get('volume')
    issue = pub.get('issue')
    pages = pub.get('pages') or pub.get('article_number') or pub.get('article')
    if volume:
        details += f' {esc(volume)}'
    if issue:
        details += f'({esc(issue)})'
    if pages:
        details += f', {esc(pages)}'
    details += f' ({esc(year)}).'
    pieces.append(details)
    doi = pub.get('doi')
    url = pub.get('url') or pub.get('doi_url')
    if doi:
        doi = str(doi).replace('https://doi.org/', '').replace('http://doi.org/', '')
        pieces.append(link(f'doi:{doi}', 'https://doi.org/' + doi))
    elif url:
        label = 'arXiv:' + str(pub.get('arxiv_id')) if pub.get('arxiv_id') else str(url).replace('https://', '').replace('http://', '')
        pieces.append(link(label, str(url)))
    return ' '.join(pieces)


def translated_education(profile: dict[str, Any], cfg: dict[str, Any], zh: bool) -> list[dict[str, Any]]:
    rows = []
    for e in profile['education']:
        row = dict(e)
        if zh:
            row.update(cfg['zh']['education'][e['institution']])
            row['display_dates'] = chinese_period(e['display_dates'])
        rows.append(row)
    return rows


def appointment_blocks(profile: dict[str, Any], cfg: dict[str, Any], zh: bool, compact: bool) -> list[Block]:
    out = []
    for i, app in enumerate(profile['appointments']):
        a = dict(app)
        if zh:
            a.update(cfg['zh']['appointment'])
            a['display_dates'] = chinese_period(app['display_dates'])
        label = f"<b>{esc(a['institution'])}</b>{sep(zh)}{esc(a['role'])}"
        out.append(Block('entry', label, f'appointments[{i}]', meta={'right': a['display_dates']}))
        host_label = a.get('host_label', 'Supervisor')
        colon = '：' if zh else ': '
        detail = f"{esc(a['department'])}{sep(zh)}{esc(host_label)}{colon}{esc(app['host'])}"
        if a.get('plan'):
            # The visit's research belongs under Education. Older records without
            # a status remain planned; an explicit current status uses present-tense copy.
            current = app.get('research_status', 'planned') == 'current'
            label = ('研究方向：' if current else '计划研究：') if zh else ('Research focus: ' if current else 'Planned research: ')
            detail += ('<br/>' if current and not zh else sep(zh)) + label + sentence_text(a['plan'], zh)
        out.append(Block('detail', detail, f'appointments[{i}].host', gap=5 if compact else 8))
    return out


def project_blocks(profile: dict[str, Any], cfg: dict[str, Any], variant: dict[str, Any]) -> list[Block]:
    zh = variant['language'].startswith('zh')
    compact = variant['compact']
    projects = {p['id']: p for p in profile['projects']}
    publications = {p['id']: p for p in profile['publications']}
    out = []
    for pid in variant['project_ids']:
        p = dict(projects[pid])
        if zh:
            p.update(cfg['zh']['projects'][pid])
            p['period'] = chinese_period(projects[pid]['period'])
        paper = publications[p['publication_id']] if p.get('publication_id') else None
        title = esc(p['title'])  # the Paper link sits right below, as on the website
        # Only a preprint needs a status label; a journal name already says
        # "published", so a "Published" badge would be noise.
        out.append(Block('project', f'<b>{title}</b>', f'projects.{pid}', meta={'right': p['status'] if paper and is_preprint(paper) else ''}))
        role = f"{esc(paper['venue'])}{sep(zh)}{esc(paper['year'])}" if paper else ''
        if paper:
            role += sep(zh) + link('Paper' if not zh else '论文', publication_url(paper))
        if p.get('code_url'):
            role += sep(zh) + link('Code' if not zh else '代码', p['code_url'])
        if role:
            out.append(Block('detail', role, f'projects.{pid}.role', gap=3))
        for i, bullet in enumerate(p['bullets']):
            out.append(Block('bullet', sentence_text(bullet, zh), f'projects.{pid}.bullets[{i}]', gap=2))
        out.append(Block('space', gap=5 if compact else 8))
    return out


def skills_blocks(profile: dict[str, Any], cfg: dict[str, Any], zh: bool) -> list[Block]:
    out = []
    for i, group in enumerate(profile['skills']):
        label = group['label']
        items = group['items']
        if zh:
            label = cfg['zh']['skill_labels'].get(label, label)
            items = [cfg['zh']['skills'].get(item, item) for item in items]
        out.append(Block('body', f'<b>{esc(label)}</b> · {esc(" / ".join(items))}', f'skills[{i}]', gap=2))
    return out


def awards_blocks(profile: dict[str, Any], cfg: dict[str, Any], zh: bool, compact: bool) -> list[Block]:
    out = []
    for i, award in enumerate(profile['awards']):
        title = cfg['zh']['awards'].get(award['title'], award['title']) if zh else award['title']
        code = sep(zh) + link('代码' if zh else 'Code', award['code_url']) if award.get('code_url') else ''
        out.append(Block('body', f"<b>{esc(award['year'])}</b>{sep(zh)}{esc(title)}{code}", f'awards[{i}]', gap=2))
    return out


def service_blocks(profile: dict[str, Any], zh: bool, compact: bool) -> list[Block]:
    """Verified peer review (ORCID). The résumé abbreviates the journal names."""
    out = []
    for i, row in enumerate(profile.get('service', [])):
        venues = row['venues']
        if compact:
            venues = [v.replace('IEEE Transactions on Image Processing', 'IEEE TIP').replace('IEEE Transactions on Computational Imaging', 'IEEE TCI') for v in venues]
        # Journals and years only: a count goes stale with every review.
        if zh:
            text = f"<b>审稿人</b>{sep(zh)}{esc('、'.join(venues))}（{esc(row['years'])}）"
        else:
            text = f"<b>{esc(row['role'])}</b>{sep(zh)}{esc(', '.join(venues))} ({esc(row['years'])})"
        out.append(Block('body', text, f'service[{i}]', gap=2))
    return out


def linked_text(row: dict[str, Any], zh: bool = False) -> str:
    """Escape a sentence and link its declared substring, if any."""
    text, target = row['text'], row.get('link_text')
    if not row.get('url') or not target or target not in text:
        return sentence_text(text, zh)
    before, after = text.split(target, 1)
    return esc(before) + link(target, row['url']) + sentence_text(after, zh)


def technical_blocks(profile: dict[str, Any], cfg: dict[str, Any], zh: bool) -> list[Block]:
    """Tools grounded in the listed research, for industry résumés only."""
    rows = cfg['zh']['internship_technical'] if zh else profile['internship_technical']
    return [Block('body', f"<b>{esc(row['label'])}</b>{sep(zh)}{linked_text(row, zh)}", f'internship_technical[{i}]', gap=1) for i, row in enumerate(rows)]


def software_blocks(profile: dict[str, Any], cfg: dict[str, Any], variant: dict[str, Any]) -> list[Block]:
    out = []
    names = variant['software_ids']
    zh = variant['language'].startswith('zh')
    for i, software in enumerate(profile['software']):
        if software['name'] not in names:
            continue
        desc = cfg['zh']['software'][software['name']] if zh else software['description']
        out.append(Block('body', f"<b>{link(software['name'], software['url'])}</b>{sep(zh)}{sentence_text(desc, zh)}", f'software[{i}]', gap=4))
    return out


def background_blocks(profile: dict[str, Any], cfg: dict[str, Any], zh: bool, compact: bool) -> list[Block]:
    rows = profile['research_background'][:1] if compact else profile['research_background']
    blocks = []
    for row in rows:
        title = row['title_zh'] if zh else row['title']
        body = row['short_zh' if zh else 'short']
        blocks.append(Block('body', f'<b>{esc(title)}</b>{sep(zh)}{esc(body)}', f'research_background.{row["id"]}', gap=5))
    return blocks


def compact_education(profile: dict[str, Any], cfg: dict[str, Any], zh: bool, internship: bool) -> list[Block]:
    out = []
    for i, row in enumerate(translated_education(profile, cfg, zh)):
        title = f"<b>{esc(row['institution'])}</b>{sep(zh)}{esc(row['degree'])}"
        dates = row['display_dates']
        if internship and row.get('expected'):
            dates += f" · 预计 {row['expected']} 年毕业" if zh else f" (expected {row['expected']})"
        out.append(Block('entry', title, f'education[{i}]', meta={'right': dates}))
        detail = esc(row['field'])
        if row.get('advisor'):
            detail += sep(zh) + (f"导师：{esc(row['advisor'])}" if zh else f"Advisor: {esc(row['advisor'])}")
        out.append(Block('detail', detail, f'education[{i}].field', gap=4))
        if i == 0:
            # The visiting appointment is part of the current PhD, so it follows it.
            out += appointment_blocks(profile, cfg, zh, True)
    return out


def model(profile: dict[str, Any], cfg: dict[str, Any], variant: dict[str, Any]) -> list[list[Block]]:
    zh = variant['language'].startswith('zh')
    compact = variant['compact']
    pubs = profile['publications']
    if not pubs:
        raise ValueError('A final CV requires verified publications in profile.json')
    pub_map = {p['id']: p for p in pubs}
    chosen = pubs if variant['publication_ids'] == 'all' else [pub_map[pid] for pid in variant['publication_ids']]
    summary_key = 'internship_summary' if compact else 'summary'
    summary = cfg['zh'][summary_key] if zh else profile['narrative']['internship_summary' if compact else 'resume_summary']
    page1 = [Block('body', esc(summary), 'narrative.internship_summary' if compact else 'narrative.resume_summary', gap=5)]
    page1.append(Block('section', '教育与科研经历' if zh else 'Education & Research Appointments'))
    page1 += compact_education(profile, cfg, zh, compact)
    page1.append(Block('section', '代表性研究' if zh else 'Selected Research'))
    page1 += project_blocks(profile, cfg, variant)
    page1.append(Block('section', '当前研究' if zh else 'Current Research'))
    current = cfg['zh']['current_summary'] if zh else profile['narrative']['current_summary']
    current_text = esc(current).replace('；', '。<br/>', 1) if zh else esc(current)
    page1.append(Block('body', current_text, 'narrative.current_summary', gap=7))
    if compact:
        # One page: open-source evidence first, then tools; device modeling stays.
        page1.append(Block('section', '开源与技术' if zh else 'Open Source & Tools'))
        page1 += technical_blocks(profile, cfg, zh)
        page1.append(Block('section', '奖励与学术服务' if zh else 'Award & Service'))
        page1 += awards_blocks(profile, cfg, zh, compact) + service_blocks(profile, zh, compact)
        return [page1]
    # Page 1 is the profile; page 2 holds the unbroken publication list, code and
    # whichever closing sections the variant's page-1 budget cannot hold.
    closing = {
        'background': [Block('section', '其他经历' if zh else 'Additional Experience')] + background_blocks(profile, cfg, zh, compact),
        'awards': [Block('section', ('奖励与学术服务' if zh else 'Award & Service') if profile.get('service') else ('奖励' if zh else 'Award'))]
                  + awards_blocks(profile, cfg, zh, compact) + service_blocks(profile, zh, compact),
    }
    on_page1 = variant.get('page1_closing', ['background', 'awards'])
    for key in on_page1:
        page1 += closing[key]
    page2 = [Block('section', '论文' if zh else 'Publications')]
    journals = sorted((p for p in chosen if not is_preprint(p)), key=lambda p: str(p['year']), reverse=True)
    preprints = [p for p in chosen if is_preprint(p)]
    page2.append(Block('subsection', '同行评议期刊论文' if zh else 'Peer-reviewed journal articles'))
    for i, pub in enumerate(journals):
        page2.append(Block('publication', pub_reference(pub), f'publications.{pub["id"]}', gap=variant.get('publication_gap', 8), meta={'number': i + 1}))
    if preprints:
        page2.append(Block('subsection', '预印本' if zh else 'Preprints'))
        for i, pub in enumerate(preprints):
            page2.append(Block('publication', pub_reference(pub), f'publications.{pub["id"]}', gap=variant.get('publication_gap', 8), meta={'number': len(journals) + i + 1}))
    page2.append(Block('section', '研究代码' if zh else 'Research Code'))
    page2 += software_blocks(profile, cfg, variant)
    for key in ['background', 'awards']:
        if key not in on_page1:
            page2 += closing[key]
    return [page1, page2]


def web_links(profile: dict[str, Any]) -> list[tuple[str, str]]:
    """Homepage first: every CV points readers back to the maintained website."""
    homepage = profile['person']['homepage']
    profiles = {x['name']: x['url'] for x in profile['profiles']}
    return [
        (homepage.replace('https://', '').rstrip('/'), homepage),
        ('GitHub / Hanyuyuan6', profiles['GitHub']),
        ('Google Scholar', profiles['Google Scholar']),
        ('ORCID / 0009-0005-7643-6331', profiles['ORCID']),
    ]


def is_preprint(pub: dict[str, Any]) -> bool:
    return any('preprint' in str(pub.get(key, '')).lower() or 'arxiv' in str(pub.get(key, '')).lower() for key in ['type', 'status', 'venue', 'journal'])


def publication_url(pub: dict[str, Any]) -> str:
    url = pub.get('url') or pub.get('doi_url')
    if is_preprint(pub) and url and str(url).startswith('https://arxiv.org/'):
        return str(url)
    if pub.get('doi'):
        doi = str(pub['doi']).replace('https://doi.org/', '').replace('http://doi.org/', '')
        return 'https://doi.org/' + doi
    if url:
        return str(url)
    raise ValueError(f'Publication has no link target: {pub.get("id")}')


def compact_reference(pub: dict[str, Any]) -> str:
    venue = pub.get('venue') or pub.get('journal')
    title = link(pub['title'], publication_url(pub))
    return f'<b>{title}</b>. <i>{esc(venue)}</i> ({esc(pub["year"])}).'


class CVTemplate:
    """One text-first ReportLab layout for all variants (no layout tables)."""
    def __init__(self, profile: dict[str, Any], config: dict[str, Any], variant: dict[str, Any], path: Path):
        self.profile, self.config, self.variant, self.path = profile, config, variant, path
        self.zh = variant['language'].startswith('zh')
        self.compact = variant['compact']
        self.palette = {k: colors.HexColor(v) for k, v in config['palette'].items()}
        self.font = 'CVChinese' if self.zh else 'CVSans'
        self.bold = 'CVChineseBold' if self.zh else 'CVSansBold'
        self.title_font = 'CVChineseBold' if self.zh else 'CVSansBold'
        self.body_size = variant['body_size']
        self.leading = variant['leading']
        self.c = canvas.Canvas(str(path), pagesize=A4, pageCompression=1, invariant=1)
        self.c.setAuthor(profile['person']['name'])
        self.c.setTitle(profile['person']['name'] + ' | ' + variant['label'])
        self.c.setSubject(config['zh']['field'] if self.zh else profile['narrative']['field'])
        self.c.setKeywords(', '.join(profile['platform_copy']['keywords']))
        self.c.setCreator(profile['person']['name'])
        self.c._doc.info.producer = ''
        self.positions: list[dict[str, Any]] = []
        self.y = 0.0

    def style(self, kind: str, **updates: Any) -> ParagraphStyle:
        settings: dict[str, Any] = dict(fontName=self.font, fontSize=self.body_size, leading=self.leading, textColor=self.palette['ink'], allowWidows=0, allowOrphans=0, alignment=TA_LEFT, splitLongWords=0, uriWasteReduce=0)
        if self.zh:
            settings['wordWrap'] = 'CJK'
        if kind == 'detail':
            settings.update(fontSize=self.body_size - 0.55, leading=self.leading - 1.0, textColor=self.palette['muted'])
        elif kind == 'publication':
            settings.update(fontName='CVSans', fontSize=self.variant['publication_size'], leading=self.variant['publication_leading'])
            settings.pop('wordWrap', None)
        elif kind in ('project', 'entry'):
            settings.update(fontSize=self.body_size + (0.2 if kind == 'project' else 0), leading=self.leading + 0.1)
        settings.update(updates)
        return ParagraphStyle(kind, **settings)

    def runs(self, text: str, font: str) -> list[tuple[str, str]]:
        """(font, text) runs of one line drawn straight on the canvas: Latin in Noto Sans on the Chinese CVs."""
        if not self.zh:
            return [(font, text)]
        latin = 'CVSansBold' if font == 'CVChineseBold' else 'CVSans'
        pieces, at = [], 0
        for run in LATIN.finditer(text):
            pieces += [(font, text[at:run.start()]), (latin, run[0])]
            at = run.end()
        return [piece for piece in pieces + [(font, text[at:])] if piece[1]]

    def line_width(self, text: str, font: str, size: float) -> float:
        return sum(pdfmetrics.stringWidth(piece, face, size) for face, piece in self.runs(text, font))

    def draw_line(self, x: float, y: float, text: str, font: str, size: float, right: bool = False) -> None:
        x -= self.line_width(text, font, size) if right else 0
        for face, piece in self.runs(text, font):
            self.c.setFont(face, size)
            self.c.drawString(x, y, piece)
            x += pdfmetrics.stringWidth(piece, face, size)

    def markup(self, text: str, kind: str) -> str:
        return latin_runs(text) if self.zh and kind != 'publication' else text

    def paragraph(self, text: str, kind: str, width: float = WIDTH, x: float = LEFT) -> float:
        p = Paragraph(self.markup(text, kind), self.style(kind))
        _, height = p.wrap(width, PAGE_H)
        if self.y - height < BOTTOM:
            raise ValueError(f'{self.variant["id"]} page overflow at {strip_markup(text)[:100]!r}; y={self.y:.1f}, height={height:.1f}')
        p.drawOn(self.c, x, self.y - height)
        self.y -= height
        return height

    def item_lines(self, items: list[str], measure: float) -> None:
        """Detail lines that break only between items, never inside a label such as 'ORCID / 0009-…'."""
        style, dot = self.style('detail'), sep(self.zh)

        def one_line(parts: list[str]) -> bool:  # set it as the renderer would, mixed fonts included
            trial = Paragraph(self.markup(dot.join(parts), 'detail'), style)
            trial.wrap(measure, 10_000)
            return len(trial.blPara.lines) <= 1

        lines: list[list[str]] = [[]]
        for item in items:
            if lines[-1] and not one_line(lines[-1] + [item]):
                lines.append([item])
            else:
                lines[-1] = lines[-1] + [item]
        for line in lines:
            self.paragraph(dot.join(line), 'detail', width=measure)

    def photo(self, top: float) -> None:
        """The website portrait, centre-cropped to 5:7, flush with the right margin."""
        record = json.loads((HERE / 'research-figures.json').read_text(encoding='utf-8'))['portrait']
        with Image.open(HERE / record['path']) as source:
            image = source.convert('RGB')
        w, h = image.size
        crop_w = round(h * PHOTO_W / PHOTO_H)
        image = image.crop(((w - crop_w) // 2, 0, (w - crop_w) // 2 + crop_w, h))
        x, y = PAGE_W - RIGHT - PHOTO_W, top - PHOTO_H
        self.c.drawImage(ImageReader(image), x, y, width=PHOTO_W, height=PHOTO_H)
        self.photo_box = (x, y, x + PHOTO_W, top)

    def header(self, number: int, total: int) -> None:
        c, p = self.c, self.profile['person']
        c.setFillColor(self.palette['paper'])
        c.rect(0, 0, PAGE_W, PAGE_H, stroke=0, fill=1)
        if number == 1:
            name_size, field_size = 24, 10.2
            name_baseline = PAGE_H - 68
            c.setFillColor(self.palette['ink'])
            name = p['name_zh'] + '  /  ' + p['name'] if self.zh else p['name']
            self.draw_line(LEFT, name_baseline, name, self.title_font, name_size)
            # Place the next line from font bounds, leaving 9 pt of clear space.
            # A fixed 13 pt baseline step overlapped a 32 pt name's descenders.
            name_bottom = name_baseline + min(pdfmetrics.getDescent(face, name_size) for face, _ in self.runs(name, self.title_font))
            field_top_offset = field_size + pdfmetrics.getDescent(self.font, field_size)
            self.y = name_bottom - 9 - field_top_offset
            c.setFont(self.font, field_size)
            c.setFillColor(self.palette['ink'])
            field = self.config['zh']['field'] if self.zh else self.profile['narrative']['field']
            c.drawString(LEFT, self.y, field)
            self.y -= 18
            dot = sep(self.zh)
            contacts = [link(p['email'], 'mailto:' + p['email']), link(p['institutional_email'], 'mailto:' + p['institutional_email']), esc(self.config['zh']['location'] if self.zh else p['location'])]
            # Beside the photo the contact lines keep an 8 pt gutter, so a longer line wraps instead of overlapping it.
            measure = WIDTH - PHOTO_W - 8 if self.zh else WIDTH
            self.item_lines(contacts, measure)
            self.y -= 3
            self.item_lines([link(label, target) for label, target in web_links(self.profile)], measure)
            if self.zh:
                self.photo(PAGE_H - 46)
            self.y -= 10 if self.compact else 13
            if self.zh and self.y > self.photo_box[1] - 3:
                raise ValueError(f"{self.variant['id']}: the first full-width block would start beside the photo")
        else:
            c.setFillColor(self.palette['ink'])
            self.draw_line(LEFT, PAGE_H - 53, p['name_zh'] + ' / ' + p['name'] if self.zh else p['name'], self.title_font, 17)
            c.setFont(self.font, 8)
            c.setFillColor(self.palette['muted'])
            c.drawRightString(PAGE_W - RIGHT, PAGE_H - 52, self.variant['label'])
            self.y = PAGE_H - 76
        c.setFillColor(self.palette['muted'])
        c.setFont(self.font, 7.3)
        updated = datetime.strptime(self.profile['updated'], '%Y-%m-%d')
        if self.zh:
            footer_label = f"{self.variant['label']}　{updated.year} 年 {updated.month} 月"
        else:
            footer_label = self.variant['label'] + ' · ' + updated.strftime('%b %Y')
        self.draw_line(LEFT, 25, footer_label, self.font, 7.3)
        self.draw_line(PAGE_W - RIGHT, 25, f'{number} / {total}', self.font, 7.3, right=True)

    def draw_block(self, block: Block, page: int) -> None:
        start = self.y
        if block.kind == 'space':
            self.y -= block.gap
            return
        if block.kind == 'section':
            # The website's roles: ink states, grey qualifies, the accent is a link. Space and
            # size set a heading apart, not colour or a rule.
            size = 12.6 if self.zh else 12.2
            self.y -= 10 if self.compact else 11
            c = self.c
            c.setFillColor(self.palette['ink'])
            c.setFont(self.bold, size)
            c.drawString(LEFT, self.y - 10, block.text)
            self.y -= 21 if self.compact else 23
        elif block.kind == 'subsection':
            self.y -= 2
            self.paragraph('<b>' + esc(block.text) + '</b>', 'detail')
            self.y -= 7
        elif block.kind in ('project', 'entry'):
            # Reserve only the width the date/status needs. Titles wrap before
            # that reserved lane; all extracted text remains in reading order.
            right = clean_text(block.meta.get('right', ''))
            rsize = self.body_size - 1.0
            rightwidth = self.line_width(right, self.font, rsize)
            reserve = rightwidth + 14 if right else 0
            self.paragraph(block.text, block.kind, width=WIDTH - reserve)
            if right:
                self.c.setFillColor(self.palette['muted'])
                self.draw_line(PAGE_W - RIGHT, start - self.leading + 3, right, self.font, rsize, right=True)
            self.y -= 2
        elif block.kind == 'bullet':
            self.c.setFillColor(self.palette['muted'])
            self.c.circle(LEFT + 2.1, self.y - 6, 1.1, stroke=0, fill=1)
            self.paragraph(block.text, 'body', width=WIDTH - 12, x=LEFT + 12)
            self.y -= block.gap
        elif block.kind == 'publication' and block.meta.get('number'):
            self.c.setFillColor(self.palette['muted'])
            self.c.setFont('CVSans', self.variant['publication_size'] - 0.5)
            self.c.drawString(LEFT, self.y - self.variant['publication_leading'] + 3, f'{block.meta["number"]:02d}')
            self.paragraph(block.text, 'publication', width=WIDTH - 23, x=LEFT + 23)
            self.y -= block.gap
        else:
            self.paragraph(block.text, block.kind)
            self.y -= block.gap
        self.positions.append({'page': page, 'kind': block.kind, 'source': block.source, 'top': round(start, 2), 'bottom': round(self.y, 2), 'text': strip_markup(block.text)})
        if self.y < BOTTOM:
            raise ValueError(f'{self.variant["id"]} page {page}: content below lower bound at {block.kind}: {strip_markup(block.text)[:90]} (y={self.y:.1f})')

    def build(self, pages: list[list[Block]]) -> dict[str, Any]:
        for number, blocks in enumerate(pages, 1):
            self.header(number, len(pages))
            for block in blocks:
                self.draw_block(block, number)
            self.c.showPage()
        self.c.save()
        return {'page_count': len(pages), 'lowest_content_y': min(p['bottom'] for p in self.positions), 'positions': self.positions}


CARD_LINES = {'Research Internship Résumé': ['Research Internship', 'Résumé']}  # one line would shrink it below the thumbnail's reach


def card_path(html_path: Path) -> Path:
    return html_path.with_name(html_path.stem + '-card.png')


def card_spec(profile: dict[str, Any], variant: dict[str, Any]) -> tuple[str, list[str], str, dict[str, str]]:
    """Name, statement, footer and palette of the CV's link-preview card (the homepage card's template)."""
    person, theme = profile['person'], load_theme(HERE)
    length = {1: 'PDF, 1 page', 2: 'PDF, 2 pages'}[variant['pages']]
    footer = f"{person['position']} · {person['institution']}   ·   {length}".replace("'", '’')
    return person['name'], CARD_LINES.get(variant['label'], [variant['label']]), footer, theme['palettes'][theme['selected']]


def write_card(profile: dict[str, Any], variant: dict[str, Any], html_path: Path) -> None:
    title, lines, footer, palette = card_spec(profile, variant)
    text_card(card_path(html_path), title, lines, footer, HERE, palette)


def render_html(profile: dict[str, Any], config: dict[str, Any], variant: dict[str, Any], pages: list[list[Block]], path: Path, source_fingerprint: str) -> None:
    zh = variant['language'].startswith('zh')
    person = profile['person']
    display_name = person['name_zh'] + ' / ' + person['name'] if zh else person['name']
    fieldname = config['zh']['field'] if zh else profile['narrative']['field']
    links = ' · '.join([link(person['email'], 'mailto:' + person['email']), link(person['institutional_email'], 'mailto:' + person['institutional_email']), esc(config['zh']['location'] if zh else person['location'])] + [link(label, target) for label, target in web_links(profile)])
    home_label = '返回主页' if zh else 'Back to homepage'
    download_label = '下载 PDF' if zh else 'Download PDF'
    actions_label = '简历操作' if zh else 'CV actions'
    toolbar = (f'<nav class="document-actions" aria-label="{actions_label}">'
               f'<a href="{esc(person["homepage"])}">{home_label}</a>'
               f'<a href="{esc(path.with_suffix(".pdf").name)}" download>{download_label}</a></nav>')
    bodies = []
    for page_no, blocks in enumerate(pages, 1):
        elements = []
        for block in blocks:
            attrs = f' class="{esc(block.kind)}"' + (f' data-source="{esc(block.source)}"' if block.source else '')
            if block.kind == 'space':
                continue
            # ReportLab-only font switches have no meaning in HTML.
            block = Block(block.kind, re.sub(r'<font name="[^"]+">(.*?)</font>', r'\1', block.text), block.source, block.gap, block.meta)
            if block.kind == 'section':
                elements.append(f'<h2{attrs}>{esc(block.text)}</h2>')
            elif block.kind == 'subsection':
                elements.append(f'<h3{attrs}>{esc(block.text)}</h3>')
            elif block.kind in ('entry', 'project'):
                right = f'<span class="right">{esc(block.meta["right"])}</span>' if block.meta.get('right') else ''
                elements.append(f'<p{attrs}><span>{block.text}</span>{right}</p>')
            elif block.kind == 'bullet':
                elements.append(f'<p{attrs}><span aria-hidden="true">•</span><span>{block.text}</span></p>')
            else:
                number = f'<span class="pub-number">{block.meta["number"]:02d}</span>' if block.meta.get('number') else ''
                elements.append(f'<p{attrs}>{number}<span>{block.text}</span></p>')
        header = f'<header><p class="document-label">{esc(variant["label"])}</p><h1>{esc(display_name)}</h1><p class="field">{esc(fieldname)}</p><p class="contact">{links}</p></header>' if page_no == 1 else f'<header class="continued"><p>{esc(display_name)}</p><span>{esc(variant["label"])}</span></header>'
        bodies.append(f'<section class="page" aria-label="Page {page_no}">{header}<main>{"".join(elements)}</main><footer><span>{esc(variant["label"])} · {esc(profile["updated"])}</span><span>{page_no} / {len(pages)}</span></footer></section>')
    palette = config['palette']
    css = f'''*{{box-sizing:border-box}}:root{{--paper:{palette['paper']};--ink:{palette['ink']};--muted:{palette['muted']};--wash:{palette['wash']};--link:{palette['link']}}}body{{margin:0;padding:32px 20px;background:var(--wash);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,"PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased;font-size:13px;line-height:1.52}}a{{color:var(--link);text-decoration:none}}a:hover{{color:var(--link);text-decoration:underline}}.document-actions{{display:flex;align-items:center;justify-content:space-between;gap:16px;max-width:794px;margin:0 auto 12px;font-size:13px;font-weight:600;line-height:1.4}}.document-actions a{{display:inline-flex;align-items:center;min-height:44px}}.page{{position:relative;max-width:794px;min-height:1123px;margin:0 auto 28px;padding:51px 59px 75px;background:var(--paper);border-radius:24px}}h1{{font-family:inherit;font-size:37px;line-height:1.18;margin:0 0 14px;font-weight:600;letter-spacing:-.024em}}.document-label{{float:right;margin:14px 0;font-size:12px;color:var(--muted)}}.field{{font-size:14px;margin:0 0 12px}}.contact{{color:var(--muted);font-size:10.5px;line-height:1.7;max-width:100%;overflow-wrap:anywhere;margin:0 0 21px}}h2{{font-size:17px;letter-spacing:-.01em;line-height:1.25;margin:26px 0 9px;font-weight:600}}h3{{font-size:11px;color:var(--muted);font-weight:600;margin:5px 0 11px}}p{{margin:0 0 4px}}.entry,.project{{display:flex;justify-content:space-between;gap:15px;font-size:13px;align-items:baseline;margin-top:4px}}.right{{font-size:11px;white-space:nowrap;color:var(--muted);font-weight:400}}.detail{{font-size:11.5px;color:var(--muted);margin-bottom:8px}}.bullet{{display:flex;gap:9px;margin-left:0;margin-bottom:4px}}.bullet>span:first-child{{color:var(--muted);flex:0 0 7px}}.publication{{display:flex;gap:14px;font-size:12px;line-height:1.5;margin-bottom:13px}}.publication i{{font-style:italic}}.pub-number{{color:var(--muted);font-size:11px;flex:0 0 17px;padding-top:2px}}.body{{margin-bottom:5px}}.continued{{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:20px}}.continued:before{{position:absolute;top:51px}}.continued p{{font-size:23px;font-weight:600}}.continued>span{{font-size:10.5px;color:var(--muted)}}footer{{position:absolute;bottom:28px;left:59px;right:59px;display:flex;justify-content:space-between;font-size:9.5px;color:var(--muted)}}.internship .page{{font-size:12.7px}}.internship h2{{margin-top:20px;margin-bottom:7px}}.internship .publication{{font-size:11.2px;margin-bottom:6px}}.internship .detail{{margin-bottom:5px}}html[lang="zh-CN"] body{{line-height:1.65}}html[lang="zh-CN"] h1{{letter-spacing:0}}@media(max-width:700px){{body{{padding:12px 8px;font-size:16px;line-height:1.6}}.page{{min-height:0;padding:30px 22px 80px}}.internship .page{{font-size:16px}}h1{{font-size:35px}}.document-label{{float:none;font-size:12px;margin:0 0 10px}}header:before{{margin-top:-10px}}.field{{font-size:15px}}.contact{{font-size:13px}}.entry,.project{{display:block;font-size:16px}}.detail,.internship .detail{{font-size:14px;line-height:1.55}}.publication,.internship .publication{{font-size:14px;line-height:1.55}}.bullet>span:last-child,.publication>span:last-child{{min-width:0;overflow-wrap:anywhere}}.right{{display:block;margin-top:3px;font-size:13px}}h2{{font-size:21px}}h3{{font-size:14px}}footer{{left:22px;right:22px}}}}@media print{{.document-actions{{display:none}}body{{padding:0;background:white}}.page{{box-shadow:none;margin:0;max-width:none;width:210mm;height:297mm;min-height:297mm;break-after:page;padding:13.5mm 15.6mm 20mm}}.page:last-child{{break-after:auto}}a{{text-decoration:none}}@page{{size:A4;margin:0}}}}'''
    title = person['name'] + ' | ' + variant['label']
    body_class = variant['id'] + (' internship' if variant['compact'] and variant['id'] != 'internship' else '')
    # Public HTML CVs sit in dist/cv/ and show the site's mark in the browser tab.
    icons = icon_links('../', icon_version(load_theme(HERE)['mark'])) if variant['destination'] == 'public' else ''
    if variant['destination'] == 'public':
        # A shared link (LinkedIn Featured, messages) previews the CV's own card, not page 1 cropped.
        page_url, card = f'{SITE_URL}cv/{path.name}', card_path(path)
        summary = f"{variant['label']} · {person['position']}, {person['institution']} · {fieldname}"
        icons += (f'<meta property="og:type" content="website"><meta property="og:url" content="{esc(page_url)}">'
                  f'<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(summary)}">'
                  f'<meta property="og:image" content="{esc(SITE_URL + "cv/" + card.name + "?v=" + card_version(*card_spec(profile, variant)))}"><meta property="og:image:width" content="1200">'
                  f'<meta property="og:image:height" content="630"><meta property="og:image:alt" content="{esc(person["name"] + ": " + variant["label"])}">'
                  '<meta name="twitter:card" content="summary_large_image">')
    content = f'<!doctype html>\n<html lang="{esc(variant["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex"><meta name="source-fingerprint" content="{source_fingerprint}"><title>{esc(title)}</title>{icons}<style>{css}</style></head><body class="{esc(body_class)}">{toolbar}{"".join(bodies)}</body></html>\n'
    content = content.replace(f' color="{LINK_COLOR}"', '')
    path.write_text(content, encoding='utf-8', newline='\n')


def wrapped_lines(template: 'CVTemplate', block: Block) -> list[str]:
    """The lines ReportLab will set for a text block, at the width the renderer uses."""
    width = {'bullet': WIDTH - 12, 'publication': WIDTH - 23}.get(block.kind, WIDTH)
    style = template.style('body' if block.kind == 'bullet' else block.kind)
    paragraph = Paragraph(template.markup(block.text, block.kind), style)
    paragraph.wrap(width, PAGE_H)
    lines = []
    for line in paragraph.blPara.lines:
        if isinstance(line, tuple):
            lines.append(' '.join(line[1]))
        else:
            lines.append(''.join(w if isinstance(w, str) else getattr(w, 'text', '') for w in line.words))
    return [re.sub(r'\s+', ' ', line).strip() for line in lines]


def typography_issues(template: 'CVTemplate', pages: list[list[Block]], zh: bool) -> list[str]:
    """Orphans, split number-unit pairs and line-initial CJK punctuation fail the build."""
    issues = []
    for blocks in pages:
        for block in blocks:
            if block.kind not in ('body', 'bullet', 'detail', 'publication') or not block.text:
                continue
            lines = wrapped_lines(template, block)
            if len(lines) > 1:
                last = lines[-1]
                cjk = len(re.findall(r'[\u4e00-\u9fff]', last))
                if (zh and cjk and len(re.sub(r'[\s。，、；：）」』]', '', last)) <= 2) or (not re.search(r'[\u4e00-\u9fff]', last) and len(last.split()) == 1 and not re.match(r'(doi:|arXiv:|https?://)', last)):
                    issues.append(f'{block.source}: orphan last line {last!r}')
            for upper, lower in zip(lines, lines[1:]):
                if re.search(r'\d$', upper) and re.match(r'(dB|%|pp|ms|nm|μm|px)\b', lower):
                    issues.append(f'{block.source}: number and unit split across lines ({upper[-12:]!r} / {lower[:12]!r})')
                if zh and re.match(r'[；，。、：）」』]', lower):
                    issues.append(f'{block.source}: line starts with punctuation {lower[:8]!r}')
    return issues


def validate_fonts(pages: list[list[Block]], variant: dict[str, Any]) -> None:
    """Check every emitted code point against the embedded font's cmap."""
    zh = variant['language'].startswith('zh')
    bodyfont = pdfmetrics.getFont('CVChinese' if zh else 'CVSans')
    pubfont = pdfmetrics.getFont('CVSans')
    failures = []
    for blocks in pages:
        for block in blocks:
            face = pubfont.face if block.kind == 'publication' else bodyfont.face
            text = strip_markup(block.text) + clean_text(block.meta.get('right', ''))
            missing = {c for c in text if not c.isspace() and ord(c) not in face.charToGlyph}
            if missing:
                failures.append({'source': block.source, 'missing': sorted(missing)})
    if failures:
        raise ValueError(f'Unsupported font glyphs: {failures}')


class AnchorCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[dict[str, str]] = []
        self.current: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'a':
            self.current = {'uri': dict(attrs).get('href') or '', 'text': ''}

    def handle_data(self, data: str) -> None:
        if self.current is not None:
            self.current['text'] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == 'a' and self.current is not None:
            self.links.append(self.current)
            self.current = None


def verify_pdf_links(path: Path, pages: list[list[Block]], positions: list[dict[str, Any]], profile: dict[str, Any]) -> dict[str, Any]:
    """Require visible link labels to lie inside real PDF URI annotations."""
    norm = lambda text: re.sub(r'\s+', '', text)
    verified = []
    publication_titles = 0
    project_papers = 0
    project_codes = 0
    header_links = [
        {'uri': 'mailto:' + profile['person'][key], 'text': profile['person'][key]}
        for key in ['email', 'institutional_email']
    ] + [{'uri': target, 'text': label} for label, target in web_links(profile)]
    with pdfplumber.open(path) as pdf:
        for page_number, blocks in enumerate(pages, 1):
            page = pdf.pages[page_number - 1]
            expected = []
            for block in blocks:
                collector = AnchorCollector()
                collector.feed(block.text)
                if not collector.links:
                    continue
                pos = next(p for p in positions if p['page'] == page_number and p['kind'] == block.kind and p['source'] == block.source)
                for anchor in collector.links:
                    # CJK font ascents can put the annotation above the flow box.
                    expected.append((anchor, block.source, page.height - pos['top'] - 8, page.height - pos['bottom'] + 8))
                if block.kind == 'publication':
                    publication_titles += 1
                if block.kind == 'detail' and block.source.startswith('projects.'):
                    project_papers += sum(a['text'] in ['Paper', '论文'] for a in collector.links)
                    project_codes += sum(a['text'] in ['Code', '代码'] for a in collector.links)
            if page_number == 1:
                expected += [(a, 'header', 0, 180) for a in header_links]
            for anchor, source, top, bottom in expected:
                annotations = [a for a in page.hyperlinks if a.get('uri') == anchor['uri'] and a['top'] >= top and a['bottom'] <= bottom]
                covered = ''.join(c['text'] for c in page.chars if any(a['x0'] - 0.6 <= (c['x0'] + c['x1']) / 2 <= a['x1'] + 0.6 and a['top'] - 0.6 <= (c['top'] + c['bottom']) / 2 <= a['bottom'] + 0.6 for a in annotations))
                if norm(anchor['text']) not in norm(covered):
                    raise ValueError(f'{path.name}: no PDF link annotation over visible {source} label {anchor["text"]!r}')
                verified.append({'page': page_number, 'source': source, 'label': anchor['text'], 'uri': anchor['uri'], 'annotation_count': len(annotations)})
    return {'verified_link_labels': len(verified), 'publication_title_links': publication_titles, 'project_paper_links': project_papers, 'project_code_links': project_codes, 'visible_labels_match_annotations': True, 'links': verified}


def validate_pdf(path: Path, pages: list[list[Block]], expected_pages: int, positions: list[dict[str, Any]], profile: dict[str, Any]) -> dict[str, Any]:
    reader = PdfReader(path)
    if len(reader.pages) != expected_pages:
        raise ValueError(f'{path.name}: expected {expected_pages} pages, got {len(reader.pages)}')
    text = '\n'.join(page.extract_text() or '' for page in reader.pages)
    if '\ufffd' in text or '\x00' in text or not text.strip():
        raise ValueError(f'{path.name}: invalid or empty extracted text')
    if 'Yuyuan Han' not in text:
        raise ValueError(f'{path.name}: candidate name missing in extraction')
    # These are the owner's explicitly selected accomplishments, not an
    # inference from the variant configuration that could itself omit one.
    plain = re.sub(r'\s+', '', text)
    required = ['TheLiftSpectrum', 'Hadamard', 'LDGI']
    if any(term not in plain for term in required):
        raise ValueError(f'{path.name}: a selected research project is missing')
    if not ('electro-optic' in text.lower() or '电光' in text):
        raise ValueError(f'{path.name}: electro-optic materials/device experience missing')
    if any(term in text for term in ['CET-6', 'Programming and modeling', 'TECHNICAL SKILLS', '专业技能']):
        raise ValueError(f'{path.name}: generic skills/language section should not be displayed')
    with pdfplumber.open(path) as actual:
        chars = actual.pages[0].chars
        name_chars = [ch for ch in chars if ch['top'] < 100 and ch['size'] >= 24]
        subtitle_chars = [ch for ch in chars if ch['top'] < 120 and abs(ch['size'] - 10.2) < 0.05]
        if not name_chars or not subtitle_chars:
            raise ValueError(f'{path.name}: cannot locate name and subtitle for spacing check')
        header_gap = min(ch['top'] for ch in subtitle_chars) - max(ch['bottom'] for ch in name_chars)
        if not 8 <= header_gap <= 16:
            raise ValueError(f'{path.name}: name/subtitle clear gap {header_gap:.2f} pt, expected 8-16 pt')
    fonts = []
    annotations = 0
    for page in reader.pages:
        annotations += len(page.get('/Annots', []))
        for f in page['/Resources'].get('/Font', {}).values():
            obj = f.get_object()
            if obj.get('/BaseFont') == '/Helvetica':
                # ReportLab installs a dormant default font; it has no CV text.
                continue
            descriptor = obj.get('/FontDescriptor')
            embedded = bool(descriptor and any(k in descriptor.get_object() for k in ['/FontFile', '/FontFile2', '/FontFile3']))
            if not embedded:
                raise ValueError(f'{path.name}: unembedded used font {obj.get("/BaseFont")}')
            fonts.append(str(obj.get('/BaseFont')))
    for blocks in pages:
        for block in blocks:
            if block.kind == 'publication':
                title = strip_markup(block.text)
                if len(title) < 15:
                    raise ValueError(f'{path.name}: empty publication block')
    return {'page_count': len(reader.pages), 'extracted_characters': len(text), 'embedded_fonts': sorted(set(fonts)), 'link_annotation_count': annotations, 'hyperlink_coverage': verify_pdf_links(path, pages, positions, profile), 'text_extractable': True, 'replacement_characters': 0, 'name_subtitle_gap_pt': round(header_gap, 2)}


def metadata_report(path: Path) -> dict[str, Any]:
    """The PDF carries only explicit, public document metadata (no XMP, no tool stamp)."""
    reader = PdfReader(path)
    info = {str(k): str(v) for k, v in (reader.metadata or {}).items()}
    if reader.trailer['/Root'].get('/Metadata') is not None:
        raise ValueError(f'{path.name}: unexpected XMP metadata stream')
    if info.get('/Producer', '') not in ('', 'unspecified'):
        raise ValueError(f'{path.name}: unexpected producer stamp {info.get("/Producer")!r}')
    allowed = {'/Author', '/Title', '/Subject', '/Creator', '/Producer', '/CreationDate', '/ModDate', '/Trapped', '/Keywords'}
    if set(info) - allowed:
        raise ValueError(f'{path.name}: unexpected metadata keys {sorted(set(info) - allowed)}')
    return {key.lstrip('/'): value for key, value in sorted(info.items())}


def read_prior(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return {}


def preserve_visual_qa(manifest: dict[str, Any], prior: dict[str, Any]) -> dict[str, Any]:
    qa = prior.get('visual_qa', {})
    hashes = {o['variant']: o['pdf']['sha256'] for o in manifest['outputs']}
    if qa.get('status') == 'passed' and qa.get('reviewed_pdf_sha256') == hashes:
        manifest['visual_qa'] = qa
    return manifest


def build(profile_path: Path, output_dir: Path, private_dir: Path | None, *, public_only: bool = False, write_manifest: bool = True) -> dict[str, Any]:
    global LINK_COLOR
    profile_path, output_dir = Path(profile_path).resolve(), Path(output_dir).resolve()
    if not public_only:
        if private_dir is None:
            raise ValueError('Building the Chinese CVs needs a private output directory')
        private_dir = Path(private_dir).resolve()
        if private_dir == HERE or HERE in private_dir.parents:
            raise ValueError('The Chinese CV must stay outside the public website repository')
        if output_dir == private_dir or output_dir in private_dir.parents:
            raise ValueError('The Chinese CV must stay outside the public output directory')
    profile = json.loads(profile_path.read_text(encoding='utf-8'))
    config_path = HERE / 'cv-variants.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))
    config['palette'] = cv_palette()
    LINK_COLOR = config['palette']['link']
    validate_translations(profile, config)
    load_fonts(chinese=not public_only)
    # Reproducible PDFs: document dates come from the profile, not the clock.
    os.environ['SOURCE_DATE_EPOCH'] = str(calendar.timegm(datetime.strptime(profile['updated'], '%Y-%m-%d').timetuple()))
    output_dir.mkdir(parents=True, exist_ok=True)
    if not public_only:
        private_dir.mkdir(parents=True, exist_ok=True)
    inputs = {'profile': {'path': profile_path.name, 'sha256': sha256(profile_path)}, 'template': {'path': Path(__file__).name, 'sha256': sha256(Path(__file__))}, 'variants': {'path': config_path.name, 'sha256': sha256(config_path)}, 'theme': {'path': 'theme.json', 'sha256': sha256(HERE / 'theme.json')}}
    fingerprint = hashlib.sha256(json.dumps({k: v['sha256'] for k, v in inputs.items()}, sort_keys=True).encode()).hexdigest()
    manifest: dict[str, Any] = {'schema_version': 2, 'built_at': datetime.now(timezone.utc).isoformat(), 'source_fingerprint': fingerprint, 'inputs': inputs, 'fonts': FONT_SOURCES, 'outputs': [], 'visual_qa': {'status': 'pending', 'method': 'render every latest PDF page and inspect it; then record hashes in cv-review.json'}}
    for variant in config['variants']:
        if public_only and variant['destination'] != 'public':
            continue
        pages = model(profile, config, variant)
        if len(pages) != variant['pages']:
            raise ValueError('Content model page count disagrees with variants config')
        validate_fonts(pages, variant)
        issues = typography_issues(CVTemplate(profile, config, variant, Path(tempfile.gettempdir()) / 'lint.pdf'), pages, variant['language'].startswith('zh'))
        if issues:
            raise ValueError(f"{variant['id']}: typography issues: {issues}")
        dest = output_dir if variant['destination'] == 'public' else private_dir
        pdf_path = dest / (variant['filename'] + '.pdf')
        html_path = dest / (variant['filename'] + '.html')
        geometry = CVTemplate(profile, config, variant, pdf_path).build(pages)
        render_html(profile, config, variant, pages, html_path, fingerprint)
        if variant['destination'] == 'public':
            write_card(profile, variant, html_path)
        checks = validate_pdf(pdf_path, pages, variant['pages'], geometry['positions'], profile)
        manifest['outputs'].append({'variant': variant['id'], 'language': variant['language'], 'destination': variant['destination'], 'metadata': metadata_report(pdf_path), 'pdf': {'path': pdf_path.name, 'sha256': sha256(pdf_path), 'bytes': pdf_path.stat().st_size}, 'html': {'path': html_path.name, 'sha256': sha256(html_path), 'bytes': html_path.stat().st_size}, 'checks': checks, 'layout': geometry, 'sources': sorted({b.source for p in pages for b in p if b.source})})
    if write_manifest:
        public_manifest = preserve_visual_qa(dict(manifest, outputs=[o for o in manifest['outputs'] if o['destination'] == 'public']), read_prior(HERE / 'cv-build.json'))
        (HERE / 'cv-build.json').write_text(json.dumps(public_manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        if not public_only:
            private_manifest = preserve_visual_qa(dict(manifest, outputs=[o for o in manifest['outputs'] if o['destination'] == 'private']), read_prior(private_dir / 'cv-build.json'))
            (private_dir / 'cv-build.json').write_text(json.dumps(private_manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
    return manifest


def pdf_signature(path: Path) -> list[dict[str, Any]]:
    """What a reader gets from each page: text and link targets."""
    pages = []
    for page in PdfReader(path).pages:
        uris = sorted(str(a.get_object().get('/A', {}).get('/URI', '')) for a in page.get('/Annots', []) or [])
        pages.append({'text': re.sub(r'\s+', ' ', page.extract_text() or '').strip(), 'uris': uris})
    return pages


def verify(profile_path: Path) -> int:
    """Rebuild the public CVs from source and require the committed PDFs to match.

    Byte-identical output is expected with the vendored fonts; if a platform's
    zlib differs, identical page text and link targets are still required.
    """
    failures, report = [], []
    with tempfile.TemporaryDirectory() as tmp:
        manifest = build(profile_path, Path(tmp), None, public_only=True, write_manifest=False)
        for output in manifest['outputs']:
            fresh = Path(tmp) / output['pdf']['path']
            committed = HERE / 'dist' / 'cv' / output['pdf']['path']
            if not committed.is_file():
                failures.append(f'missing committed {committed.name}')
                continue
            identical = sha256(fresh) == sha256(committed)
            same_reading = identical or pdf_signature(fresh) == pdf_signature(committed)
            report.append({'pdf': committed.name, 'byte_identical': identical, 'same_text_and_links': same_reading})
            if not same_reading:
                failures.append(f'{committed.name} is stale: rebuild locally with build.py and review the pages')
    print(json.dumps({'passed': not failures, 'outputs': report, 'failures': failures}, ensure_ascii=False, indent=2))
    return 1 if failures else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, default=HERE / 'profile.json')
    parser.add_argument('--out', type=Path, default=HERE / 'dist' / 'cv')
    parser.add_argument('--private-out', type=Path)
    parser.add_argument('--public-only', action='store_true', help='Build only the English public CVs (no system fonts needed).')
    parser.add_argument('--verify', action='store_true', help='Rebuild public CVs in a temporary directory and compare with dist/cv.')
    args = parser.parse_args()
    if args.verify:
        raise SystemExit(verify(args.profile))
    manifest = build(args.profile, args.out, args.private_out, public_only=args.public_only)
    print(json.dumps({'source_fingerprint': manifest['source_fingerprint'], 'outputs': [{'variant': o['variant'], 'pages': o['checks']['page_count'], 'pdf': o['pdf']['path'], 'html': o['html']['path']} for o in manifest['outputs']]}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
