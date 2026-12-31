#!/usr/bin/env python3
"""从 Nginx 日志生成聚合看板及 GoAccess 明细。"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
import gzip
from hashlib import sha256
import json
import os
from html import escape, unescape
from pathlib import Path
import re
from string import Template
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

TEMPLATE = Path(__file__).with_name('dashboard.html')
LOG_PATTERN = re.compile(
    r'(?:(?P<host>[A-Za-z0-9_.-]+) )?(?P<ip>\S+) - - \[(?P<stamp>[^\]]+)\] '
    r'"(?P<method>\S+) (?P<path>/\S*) HTTP/[^"]+" (?P<status>\d{3}) \d+ "(?P<referrer>[^"]*)" "(?P<agent>[^"]*)"'
)
BOT = re.compile(r'bot\b|crawl|spider|slurp|headless|curl/|wget/|python-requests|^-$', re.I)
PAGE = re.compile(r'^/(?:[^/.]+/)*(?:[^/.]+\.html?)?$')
TITLE = re.compile(r'<title\b[^>]*>(.*?)</title\s*>', re.I | re.S)
ARTICLE_VIEWS_PATH = '/article-views.json'


def log_lines(log):
    for path in [log, *sorted(log.parent.glob(log.name + '.[0-9]*'))]:
        try:
            with (gzip.open if path.suffix == '.gz' else open)(
                path, mode='rt', encoding='utf-8', errors='replace'
            ) as source:
                yield from source
        except FileNotFoundError:
            # 文件可能恰好被日志轮转移走，下次刷新会从新文件读取。
            continue


def report_line(match, host, recovered, retained):
    # 兼容旧占位符。即使日志配置失误，也不把来源中的凭据、查询或片段传给报表。
    line = match.string
    referrer = match['referrer']
    if referrer == '-' and recovered:
        digest = sha256(line.encode()).hexdigest()
        if digest in recovered:
            referrer = retained[digest] = recovered[digest]
    safe = re.match(r'^(https?://[a-z0-9.-]+(?:/[a-z0-9._~%/-]*)?)(?:[?#]|$)', referrer, re.I | re.ASCII)
    value = safe[1] if safe else '-'
    return host + ' ' + line[match.start('ip'):match.start('referrer')] + value + line[match.end('referrer'):] + '\n'


def published_articles(root, prefix):
    sitemap = ElementTree.parse(root / 'sitemap.xml')
    paths = (unquote(urlsplit(node.text).path) for node in sitemap.iterfind('.//{*}loc') if node.text)
    return {path for path in paths if path.startswith(prefix) and path != prefix and path.endswith('/')}


def write_json(path, data, mode):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(data, output, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
            output.write('\n')
            output.close()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def publish_article_views(destination, history, current_days, paths):
    saved_days = json.loads(history.read_text(encoding='utf-8')) if history.is_file() else {}
    for day, article_hits in current_days.items():
        saved = saved_days.setdefault(day, {})
        for path, count in article_hits.items():
            # 保留已统计的结果，避免日志轮转导致当天计数倒退。
            saved[path] = max(count, saved.get(path, 0))

    totals = Counter()
    for article_hits in saved_days.values():
        totals.update(article_hits)
    write_json(history, saved_days, 0o600)
    write_json(destination, {path: totals[path] for path in paths}, 0o644)


def date_label(date):
    return f'{date.month}/{date.day}'


def columns_html(days, visitors, since, axis_max):
    columns = []
    for day in days:
        date = date_label(day)
        count = len(visitors[day])
        display = f'{count:,}' if day >= since.date() else '—'
        description = f'{date}，{display} 人' if display != '—' else f'{date}，暂无记录'
        today = ' current-day' if day == days[-1] else ''
        columns.append(f'''<div class="column{today}" tabindex="0" role="img" aria-label="{description}">
      <div class="bar" style="--height:{count / axis_max:.3%}" aria-hidden="true">
        <span class="value num">{display}</span></div>
      <span class="day" aria-hidden="true">{date}</span></div>''')
    return '\n'.join(columns)


def article_title(root, path):
    fallback = unquote(path).rstrip('/').split('/')[-1]
    file = (root / (unquote(path).lstrip('/') + ('index.html' if path.endswith('/') else ''))).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        return fallback
    with file.open(encoding='utf-8', errors='replace') as source:
        match = TITLE.search(source.read(32768))
    return unescape(match.group(1)).strip() if match else fallback


def articles_html(root, counter):
    if not counter:
        return '<p class="empty">近 7 天暂无文章访问记录。</p>'
    articles = sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:8]
    maximum = articles[0][1]
    rows = []
    for rank, (path, count) in enumerate(articles, start=1):
        title = escape(article_title(root, path))
        rows.append(f'''<tr><td class="rank num">{rank}</td><td class="article-title">{title}</td>
      <td><div class="count-wrap"><span class="meter" aria-hidden="true">
      <i style="--share:{count / maximum:.0%}"></i></span><span class="count-num num">{count:,}</span></div></td></tr>''')
    return '''<table aria-labelledby="articles"><thead><tr><th scope="col" class="rank">排名</th>
      <th scope="col">文章</th><th scope="col" class="count">浏览次数</th></tr></thead><tbody>''' + '\n'.join(rows) + '</tbody></table>'


GOACCESS_FORMAT = '%v %h - - [%d:%t %^] "%r" %s %b "%R" "%u"'
GOACCESS_VISITOR_CHART_STYLE = '''<style>
/* 每日独立访客图沿用原生图例的配色。 */
#chart-visitors {
    --hits-color: #447fb3;
    --visitors-color: #ff6854;
}
.dark #chart-visitors {
    --hits-color: #007bc3;
    --visitors-color: #ff303e;
}
.dark.purple #chart-visitors {
    --visitors-color: #d048b6;
}
#chart-visitors rect.legend.y0 { fill: var(--hits-color); }
#chart-visitors rect.legend.y1 { fill: var(--visitors-color); }
#chart-visitors .line0 { stroke: var(--hits-color); }
#chart-visitors .line1 { stroke: var(--visitors-color); }
#chart-visitors .chart-tooltip .blue { background-color: var(--hits-color); }
#chart-visitors .chart-tooltip .red { background-color: var(--visitors-color); }
</style>'''


def run_goaccess(log, output, locale, theme=None):
    preferences = ['--html-prefs=' + json.dumps({'theme': theme})] if theme else []
    subprocess.run([
        'goaccess', str(log), '--log-format=' + GOACCESS_FORMAT,
        '--date-format=%d/%b/%Y', '--time-format=%T', '--anonymize-ip',
        '--ignore-crawlers', '--http-protocol=no', '--enable-panel=VIRTUAL_HOSTS', '--enable-panel=REFERRERS', '--ignore-panel=HOSTS',
        '--no-progress', *preferences, '-o', str(output),
    ], check=True, timeout=12, env={
        'PATH': '/usr/bin:/bin',
        'LANG': locale,
        # Nginx 日志使用 Jan、Nov 等英文月份。
        'LC_TIME': 'C',
    })
    # GoAccess 可能在 HTML 中输出无效 UTF-8，仅替换无法解码的字节。
    html = output.read_text(encoding='utf-8', errors='replace')
    output.write_text(html.replace('</head>', GOACCESS_VISITOR_CHART_STYLE + '</head>', 1), encoding='utf-8')


def render(args, now):
    since = datetime.fromisoformat(args.since).astimezone(now.tzinfo)
    days = [now.date() - timedelta(days=offset) for offset in range(6, -1, -1)]
    first_available = now.date()
    # 可选的旧日志补录索引只保存行摘要和脱敏来源。
    index = args.output / 'recovered-referrers.json'
    recovered = json.loads(index.read_text(encoding='utf-8')) if index.is_file() else {}
    retained = {}
    snapshot_start = max(since.date(), now.date() - timedelta(days=29))
    yesterday = days[-2]
    yesterday_cutoff = now - timedelta(days=1)
    visitors = defaultdict(set)
    previous = set()
    articles = Counter()
    root = args.public_root.resolve(strict=True)
    public_articles = published_articles(root, args.article_prefix) if args.public_article_views else set()
    public_views = defaultdict(Counter)
    args.output.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix='.refresh-', dir=args.output) as temporary:
        stage = Path(temporary)
        log = stage / 'sanitized.log'
        snapshot = stage / 'range-lines'
        with log.open('w', encoding='utf-8') as report, snapshot.open('w', encoding='utf-8') as ranges:
            for line in log_lines(args.log):
                line = line.rstrip('\n')
                match = LOG_PATTERN.fullmatch(line)
                if not match:
                    continue
                hit = match.groupdict()
                moment = datetime.strptime(hit['stamp'], '%d/%b/%Y:%H:%M:%S %z').astimezone(now.tzinfo)
                if not since <= moment <= now:
                    continue
                path = hit['path']
                if path.startswith(('/admin/', '/admin-auth/')) or path in ('/admin', '/github-webhook/', ARTICLE_VIEWS_PATH):
                    continue
                host = hit['host'] or args.legacy_host
                is_page_view = hit['method'] == 'GET' and hit['status'] in ('200', '304') and not BOT.search(hit['agent'])
                if public_articles and host == args.legacy_host and is_page_view and path.startswith(args.article_prefix):
                    article_path = unquote(path).removesuffix('index.html') if path.endswith('/index.html') else unquote(path)
                    if article_path in public_articles:
                        public_views[moment.date().isoformat()][article_path] += 1

                if moment.date() < (snapshot_start if args.range_snapshot else days[0]):
                    continue
                normalized = report_line(match, host, recovered, retained)
                if args.range_snapshot:
                    first_available = min(first_available, moment.date())
                    local_stamp = moment.strftime('%d/%b/%Y:%H:%M:%S %z')
                    ranges.write(moment.date().isoformat() + '\t' + normalized.replace(hit['stamp'], local_stamp, 1))
                if moment.date() < days[0]:
                    continue
                report.write(normalized)
                if not is_page_view or not PAGE.fullmatch(path):
                    continue
                if path.endswith('/index.html'):
                    path = path.removesuffix('index.html')
                visitor = (hit['ip'], hit['agent'])
                visitors[moment.date()].add(visitor)
                if moment.date() == yesterday and moment <= yesterday_cutoff:
                    previous.add(visitor)
                if path.startswith(args.article_prefix) and path != args.article_prefix:
                    articles[path] += 1

        today_total = len(visitors[days[-1]])
        if since > datetime.combine(yesterday, time.min, tzinfo=now.tzinfo):
            comparison = '采集满一个自然日后显示昨日同期对比'
        elif previous:
            delta = today_total - len(previous)
            comparison = f'较昨日同期 <strong>{delta:+,} 人（{delta / len(previous):+.1%}）</strong>'
        else:
            comparison = f'昨日同期 0 人 · 今日 {today_total:,} 人'

        maximum = max(len(visitors[day]) for day in days)
        step = max(1, (maximum + 3) // 4)
        if step > 4:
            interval = 10 ** (len(str(step)) - 1)
            step = ((step + interval - 1) // interval) * interval
        axis = ''.join(f'<li>{step * tick:,}</li>' for tick in range(4, -1, -1))
        coverage = f'自 {since:%m/%d %H:%M} 开始采集。' if since.date() >= days[0] else ''
        rendered = Template(TEMPLATE.read_text(encoding='utf-8')).substitute(
            admin_path=escape(args.admin_path, quote=True),
            updated_label=f'更新于 {now:%m/%d %H:%M}（{escape(args.timezone)}）',
            today_iso=now.date().isoformat(),
            today_label=f'{now.month} 月 {now.day} 日',
            today_total=f'{today_total:,}',
            comparison=comparison,
            axis=axis,
            columns=columns_html(days, visitors, since, step * 4),
            date_range=f'{date_label(days[0])} – {date_label(days[-1])}',
            articles=articles_html(root, articles),
            coverage=coverage,
        )
        (stage / 'index.html').write_text(rendered, encoding='utf-8')
        details = stage / 'details.html'
        if log.stat().st_size:
            run_goaccess(log, details, args.goaccess_locale)
        else:
            details.write_text(
                '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>GoAccess 请求明细</title>'
                '<p>暂无请求记录。</p><a href="./">返回访问统计</a></html>', encoding='utf-8'
            )
        if args.range_snapshot:
            target = args.range_snapshot
            with TemporaryDirectory(prefix='.range-', dir=target.parent) as staging:
                snapshot_with_header = Path(staging) / 'range.log'
                with snapshot.open('rb') as source, snapshot_with_header.open('wb') as destination:
                    destination.write(f'{first_available} {now.date()} {args.timezone}\n'.encode('ascii'))
                    for line in source:
                        destination.write(line)
                group = target.parent.stat().st_gid
                if snapshot_with_header.stat().st_gid != group:
                    os.chown(snapshot_with_header, -1, group)
                snapshot_with_header.chmod(0o640)
                snapshot_with_header.replace(target)
        for filename in ('details.html', 'index.html'):
            output = stage / filename
            output.chmod(0o644)
            output.replace(args.output / filename)
    # 原记录轮转过期时同步清理补录索引。
    if len(retained) != len(recovered):
        write_json(index, retained, 0o600)
    if args.public_article_views:
        publish_article_views(args.public_article_views, args.output / 'article-views-days.json', public_views, public_articles)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--log', type=Path, required=True)
    cli.add_argument('--output', type=Path, required=True)
    cli.add_argument('--public-root', type=Path, required=True)
    cli.add_argument('--since', required=True, help='日志开始时间，带时区的 ISO 8601')
    cli.add_argument('--timezone', default='Asia/Shanghai')
    cli.add_argument('--legacy-host', default='legacy', help='没有域名字段的旧日志所归属的域名')
    cli.add_argument('--range-snapshot', type=Path, help='写入受保护的日期报表日志快照')
    cli.add_argument('--public-article-views', type=Path, help='写入只含文章 URL 与累计浏览次数的公开 JSON')
    cli.add_argument('--goaccess-locale', default='C', help='GoAccess 报表语言，例如 zh_CN.UTF-8')
    cli.add_argument('--article-prefix', default='/posts/')
    cli.add_argument('--admin-path', default='/admin/')
    arguments = cli.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', arguments.legacy_host):
        cli.error('--legacy-host 需要有效的域名')
    render(arguments, datetime.now(ZoneInfo(arguments.timezone)))
