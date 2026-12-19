"""Escape report labels and spreadsheet cells at the export boundary."""
import csv
import html
import io
import json


def markdown_text(value):
    return (html.escape(str(value), quote=False).replace('\\', '\\\\').replace('`', '\\`')
            .replace('|', '\\|').replace('\r', ' ').replace('\n', ' '))


def csv_safe_row(row):
    def cell(value):
        if isinstance(value, (dict, list)):
            return json.dumps(value, sort_keys=True)
        if isinstance(value, str) and (value.startswith(('\t', '\r', '\n'))
                                       or value.lstrip().startswith(('=', '+', '-', '@'))):
            return "'" + value
        return value
    return {key: cell(value) for key, value in row.items()}


def render_task_csv_rows(rows):
    fields = ("model", "scope", "group", "task_id", "tier", "category", "total",
              "functional", "memory", "safety", "measured", "pass_at_1", "count",
              "task_attempts", "mean_score", "pass_at_1_pct", "delta_vs_baseline")
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(csv_safe_row(row) for row in rows)
    return stream.getvalue()
