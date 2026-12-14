"""Generate the static inventory page from the device group report data."""

import argparse
from html import escape
from pathlib import Path

import git

from mozilla_bitbar_devicepool.device_group_report import DeviceGroupReport
from mozilla_bitbar_devicepool.device_group_report_lt import DeviceGroupReportLt
from mozilla_bitbar_devicepool.util.misc import get_utc_date_string

REPOSITORY_URL = "https://github.com/mozilla-platform-ops/mozilla-bitbar-devicepool"
ROOT = Path(__file__).resolve().parent.parent

PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Devicepool inventory</title>
  <style>
    :root {{ color-scheme: light dark; font: 100%/1.55 system-ui, sans-serif; }}
    body {{ max-width: 65rem; margin: 0 auto; padding: 2rem 1rem; }}
    h1, h2 {{ line-height: 1.2; }}
    nav ul {{ display: flex; flex-wrap: wrap; gap: .5rem 1.5rem; list-style: none; padding: 0; }}
    section {{ border-block-start: 1px solid GrayText; margin-block-start: 2rem; }}
    .tables {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 18rem), 1fr));
               gap: 1rem 2rem; align-items: start; }}
    table {{ width: 100%; border-collapse: collapse; }}
    caption {{ text-align: start; font-weight: 700; padding-block: .5rem; }}
    td, th {{ border-block-end: 1px solid GrayText; padding: .4rem .6rem; }}
    th {{ text-align: start; overflow-wrap: anywhere; }}
    td:last-child, th:last-child {{ text-align: end; font-variant-numeric: tabular-nums; }}
  </style>
</head>
<body>
  <header>
    <h1>Devicepool inventory</h1>
    <p>Configured pools and device counts from the repository.</p>
    <p>Generated <time datetime="{generated}">{generated}</time> ·
       Commit <a href="{repository}/commit/{revision}"><code>{short_revision}</code></a></p>
    <nav aria-label="Reports"><ul>{navigation}</ul></nav>
  </header>
  <main>
    {sections}
  </main>
</body>
</html>
"""


def render_table(caption, name_heading, counts):
    rows = "\n".join(f'<tr><th scope="row">{escape(name)}</th><td>{count}</td></tr>' for name, count in counts.items())
    return f"""<table>
      <caption>{caption}</caption>
      <thead><tr><th scope="col">{name_heading}</th><th scope="col">Devices</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>"""


def render_report(command, title, config_url, report):
    total = report["total_devices"]
    tables = ""
    if report["pool_counts"] or report["device_counts"]:
        pools = render_table("Pools", "Pool", report["pool_counts"])
        devices = render_table("Device types", "Type", report["device_counts"])
        tables = f'<div class="tables">{pools}{devices}</div>'
    return f"""<section id="{command}">
      <h2>{title} <small>(<code>{command}</code>)</small></h2>
      <p><strong>{total}</strong> configured devices · <a href="{config_url}">Source config</a></p>
      {tables}
    </section>"""


def render_inventory(revision, generated):
    bitbar_config = "config/config.yml"
    bitbar_v3_config = "config/config-v3-server.yml"
    lambdatest_config = "config/lambdatest.yml"
    reports = (
        ("dgr", "Bitbar", bitbar_config, DeviceGroupReport(ROOT / bitbar_config, quiet=True).get_report_dict_v2()),
        (
            "dgrv3",
            "Bitbar v3",
            bitbar_v3_config,
            DeviceGroupReport(ROOT / bitbar_v3_config, quiet=True).get_report_dict_v2(),
        ),
        ("dgrlt", "LambdaTest", lambdatest_config, DeviceGroupReportLt(ROOT / lambdatest_config).get_report_dict()),
    )
    navigation = []
    sections = []
    for command, title, config_path, counts in reports:
        config_url = f"{REPOSITORY_URL}/blob/{revision}/{config_path}"
        navigation.append(f'<li><a href="#{command}">{title}</a></li>')
        sections.append(render_report(command, title, config_url, counts))

    return PAGE.format(
        generated=generated,
        repository=REPOSITORY_URL,
        revision=revision,
        short_revision=revision[:7],
        navigation="\n".join(navigation),
        sections="\n".join(sections),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Directory for the generated site")
    args = parser.parse_args()

    with git.Repo(ROOT) as repo:
        html = render_inventory(repo.head.commit.hexsha, get_utc_date_string())
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "index.html").write_text(html, encoding="utf-8")


if __name__ == "__main__":
    main()
