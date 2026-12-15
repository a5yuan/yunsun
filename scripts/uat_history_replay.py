"""Offline three-field history UAT. Run as a standalone process, not in the app."""
import json
import os
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = ('boss', 'xhs', 'zhaopin')
FIELDS = ('encrypt_job_id', 'title', 'company')
BASELINE = (126, 2813, 1720)


def check(ok):
    if not ok:
        raise AssertionError


def offline(event, args):
    if event.startswith(('socket.', 'subprocess.')) or event == 'os.system':
        raise PermissionError


def sanitize(output):
    numbers = {key: {} for key in FIELDS}
    first = {}
    files = rows = missing = 0
    for platform in PLATFORMS:
        source = ROOT / 'output' / platform
        check(source.resolve() == source)
        dest = output / platform
        dest.mkdir(parents=True, exist_ok=True)
        check(dest.resolve() == dest and not any(dest.iterdir()))
        paths = sorted(source.glob('jobs_*.json'), key=lambda p: p.name)
        counts = Counter()
        for index, path in enumerate(paths):
            check(path.resolve() == path and path.is_file() and path.stat().st_nlink == 1)
            with path.open(encoding='utf-8-sig') as stream:
                records = json.load(stream)
            check(isinstance(records, list))
            clean = []
            for record in records:
                check(isinstance(record, dict))
                item = {}
                for field, mapping in numbers.items():
                    value = record.get(field)
                    text = str(value or '')
                    if not text.strip():
                        counts[field] += 1
                        if field in record:
                            item[field] = None if value is None else ''
                        continue
                    if field == 'encrypt_job_id':
                        text = text.strip()
                    number = mapping.setdefault(text, len(mapping) + 1)
                    item[field] = f'UAT-{field[0]}-{number:09d}'
                clean.append(item)
                counts['rows'] += 1
                if item.get('encrypt_job_id'):
                    key = platform, item['encrypt_job_id']
                    if key not in first:
                        counts['unique'] += 1
                        first[key] = item
                    elif item != first[key]:
                        counts['conflicts'] += 1
            (dest / f'jobs_{index:06d}.json').write_text(json.dumps(clean), encoding='utf-8')
        print(platform, 'files', len(paths), 'rows', counts['rows'], 'unique', counts['unique'],
              'missing(id,title,company)', *(counts[k] for k in FIELDS), 'conflicts', counts['conflicts'])
        files += len(paths)
        rows += counts['rows']
        missing += counts['encrypt_job_id']
    actual = files, rows, len(first)
    print('actual', actual, 'delta', tuple(a - b for a, b in zip(actual, BASELINE)))
    return first, rows - missing, actual == BASELINE


def pages(service, expected, q=''):
    seen = {}
    cursor = None
    n = 0
    while True:
        page = service.search(q=q, cursor=cursor, limit=50)
        n += 1
        check(page['total'] == len(expected))
        check(len(page['items']) == min(50, len(expected) - len(seen)))
        for row in page['items']:
            key = row['platform'], row['source_id']
            check(key in expected and key not in seen)
            check(all((row[k] or '') == (expected[key].get(k) or '') for k in ('company', 'title')))
            seen[key] = row['job_id']
        cursor = page['next_cursor']
        if not cursor:
            break
        check(len(seen) < len(expected))
    check(seen.keys() == expected.keys() and len(set(seen.values())) == len(expected))
    print('pages', n, 'items', len(seen), 'last', len(page['items']))
    return seen


def replay(data, app):
    from src import app_paths
    from src.history_migration import HistoryMigration, HistoryError
    from src.library_service import LibraryService
    from src.workbench_service import WorkbenchService

    check(Path(app_paths.data_root()) == data and Path(app_paths.app_data_dir()) == app)
    check(Path(app_paths.default_output_dir()) == data / 'output')
    expected, occurrences, matches = sanitize(data / 'output')
    migration = HistoryMigration()
    before = migration.inspect()
    batch = before['batch_id']
    print('inspect jobs/diffs', before['jobs'], len(before['diffs']))
    check(before['jobs'] == len(expected) == len(before['diffs']))
    for attempt in (1, 2):
        staged = migration.stage(batch)
        report = migration.inspect()
        print('stage', attempt, 'files/jobs/occurrences/diffs/unrecognized', len(staged['staged']),
              staged['jobs'], staged['occurrences'], len(report['diffs']), len(report['unrecognized']))
        check(staged['jobs'] == len(expected) and staged['occurrences'] == occurrences)
        check(not report['diffs'] and report['batch_id'] == batch)
    for reason in ('conflicting_content', 'missing_encrypt_job_id'):
        print(reason, sum(r['reason'] == reason for r in report['unrecognized']))
    try:
        route = migration.activate(batch)
    except HistoryError as exc:
        if exc.code != 'DIFF_BLOCKED' or report['can_switch']:
            raise
        print('activate DIFF_BLOCKED')
    else:
        check(report['can_switch'] and route['writer'] == 'sqlite')
        print('activate sqlite')

    library = LibraryService()
    ids = pages(library, expected)
    for field in ('company', 'title'):
        values = Counter(item[field] for item in expected.values() if item.get(field))
        query = values.most_common(1)[0][0]
        subset = {k: v for k, v in expected.items() if v.get(field) == query}
        print('search', field)
        check(pages(library, subset, query) == {k: ids[k] for k in subset})
    pages(library, {}, 'UAT-no-match')
    samples = []
    for platform in PLATFORMS:
        key = next(k for k in ids if k[0] == platform)
        job = library.detail(ids[key])
        check((job['platform'], job['source_id']) == key and job['job_id'] == ids[key])
        check(all((job.get(f) or '') == (expected[key].get(f) or '') for f in ('title', 'company')))
        check(not job['submitted'] and not job['drafted'])
        samples.append(ids[key])
    print('details', len(samples))
    board = WorkbenchService()
    for key in samples:
        check(board.add_favorite(key)['created'])
        check(not board.add_favorite(key)['created'])
    result = board.submit_batch('uat-review', samples, 'review')
    check(not result['replayed'] and result['batch']['counts']['done'] == len(samples))
    reopened = WorkbenchService()
    check(reopened.submit_batch('uat-review', samples, 'review')['replayed'])
    check(reopened.get_batch('uat-review')['job_ids'] == sorted(samples))
    for key in samples:
        check(not reopened.add_favorite(key)['created'])
        check(reopened.remove_favorite(key)['removed'])
        check(not reopened.remove_favorite(key)['removed'])
        detail = LibraryService().detail(key)
        check(not detail['submitted'] and not detail['drafted'])
    print('favorite/review/reopen OK', len(samples))
    return 0 if matches and report['can_switch'] else 2


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(offline)
    with TemporaryDirectory(dir=ROOT, prefix='.uat-history-') as folder:
        root = Path(folder)
        data, app = root / 'data', root / 'app'
        data.mkdir()
        app.mkdir()
        os.environ.update(BOSS_DATA_DIR=str(data), BOSS_APPDATA_DIR=str(app))
        sys.path.insert(0, str(ROOT))
        status = replay(data, app)
    check(not root.exists())
    print('cleanup OK')
    return status


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        # No traceback, filenames, exception messages or input values in diagnostics.
        trace = exc.__traceback__
        while trace.tb_next and trace.tb_next.tb_frame.f_code.co_filename == __file__:
            trace = trace.tb_next
        print('FAILED', type(exc).__name__, 'script line', trace.tb_lineno)
        sys.exit(1)
