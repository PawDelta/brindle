import { useState, type ReactNode } from "react";
import type { MediaAnalyticsDTO, MediaAnalyticsPostDTO as Post } from "../../api/schema";
import { PlatformMark } from "../parts";
import { LIVE_POST_LINK } from "../PostLinks";
import type { Platform } from "../types";
import { usableRange, calendarDay, DAY, DIMENSIONS, formatName, groupKey, groupLabel, measure, METRICS, metricValue, networkName, periodChange, type Dimension, type Metric } from "./analyticsData";
import { download, toCsv, toXlsx, type Cell } from "./exportFile";
import "./AnalyticsView.css";

export type Range = { days: 7 | 30 | 90 } | { from: string; to: string };

const fmt = (value: number | null, metric: Metric = "posts") => value === null ? "–"
  : metric === "engagement" ? `${(value * 100).toFixed(1)}%` : Math.round(value).toLocaleString();
const date = (value: string | number) => new Date(value).toLocaleDateString(undefined, {
  timeZone: "UTC", day: "numeric", month: "short",
});
const dateSpan = (from: string, to: string) => `${date(from)} to ${date(to)} ${to.slice(0, 4)}`;

function deltaLabel(metric: Metric, now: number | null, before: number | null) {
  const change = periodChange(metric, now, before);
  if (change === null) return null;
  const amount = Math.abs(change);
  const rounded = metric === "engagement" ? Number((amount * 100).toFixed(1))
    : Math.round(metric === "posts" ? amount : amount * 100);
  if (rounded === 0) return { text: "no change", direction: "muted" };
  const label = metric === "posts" ? fmt(amount) : metric === "engagement"
    ? `${rounded.toFixed(1)} pt` : `${rounded}%`;
  return { text: `${change > 0 ? "▲" : "▼"} ${label}`, direction: change > 0 ? "up" : "down" };
}

function Delta({ metric, now, before }: { metric: Metric; now: number | null; before: number | null }) {
  const label = deltaLabel(metric, now, before);
  return <span className={`an-${label?.direction ?? "muted"}`}>{label?.text ?? "–"}</span>;
}

function Chart({ start, days, posts, metric, now, before, prior }: {
  start: string; days: number; posts: Post[]; metric: Metric; now: number | null; before: number | null; prior: Post[];
}) {
  const origin = Date.parse(start);
  const buckets = Array.from({ length: days }, (): Post[] => []);
  for (const post of posts) buckets[(calendarDay(post.sentAt) - origin) / DAY]?.push(post);
  const points = buckets.map((bucket) => metricValue(bucket, metric));
  const priorAverage = metric === "engagement" || before === null ? before : before / days;
  const max = Math.max(priorAverage ?? 0, ...points.map((point) => point ?? 0));
  const rawStep = Math.max(metric === "engagement" ? .01 : 1, max / 3);
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const step = [1, 2, 5, 10].find((factor) => factor * magnitude >= rawStep)! * magnitude;
  const ticks = Array.from({ length: 4 }, (_, index) => step * index);
  const height = (value: number) => `${value / (step * 3) * 100}%`;
  const label = METRICS.find(([key]) => key === metric)![1];
  const hasBaseline = priorAverage !== null && prior.length > 0;
  const tickDays = [...new Set(Array.from({ length: 5 }, (_, index) => Math.round(index * (days - 1) / 4)))];
  return (
    <div className="an-chart">
      <div className="an-chart-total">
        <strong>{fmt(now, metric)}</strong>
        <span>{metric === "engagement" ? "share of impressions" : label.toLowerCase()}</span>
        <Delta metric={metric} now={now} before={before} />
        {before !== null && <span className="an-chart-before">{fmt(before, metric)} in the period before</span>}
      </div>
      {now === null
        ? <p className="an-no-chart">No {label.toLowerCase()} reported in this period.</p>
        : <>
          <div className="an-plot" role="img" aria-label={`Daily ${label.toLowerCase()}`}>
            <div className="an-y-axis">
              {ticks.map((tick) => <span key={tick} style={{ bottom: height(tick) }}>{fmt(tick, metric)}</span>)}
            </div>
            <div className="an-bars">
              {ticks.slice(1).map((tick) => <i key={tick} className="an-gridline" style={{ bottom: height(tick) }} />)}
              {hasBaseline && <i className="an-baseline" style={{ bottom: height(priorAverage) }} />}
              {points.map((point, index) => (
                <div key={index} title={`${date(origin + index * DAY)} · ${fmt(point, metric)}`}>
                  {point !== null && <i style={{ height: height(point) }} />}
                </div>
              ))}
            </div>
          </div>
          <div className="an-x-axis">
            {tickDays.map((day) => <span key={day}>{date(origin + day * DAY)}</span>)}
          </div>
          <div className="an-chart-key">
            <span>This period</span>
            {hasBaseline && <span>{metric === "engagement" ? "Rate" : "Daily average"}, the period before</span>}
          </div>
        </>}
    </div>
  );
}

function Findings({ current, previous, takeaways, platform }: {
  current: Post[]; previous: Post[]; takeaways: MediaAnalyticsDTO["takeaways"]; platform: string;
}) {
  const metric = platform === "bluesky" ? "likes" : "impressions";
  const measured = current.filter((post) => post[metric] !== null);
  const prior = previous.filter((post) => post[metric] !== null);
  const average = measured.length ? metricValue(measured, metric)! / measured.length : 0;
  const priorAverage = prior.length ? metricValue(prior, metric)! / prior.length : 0;
  const gap = Math.max(average, priorAverage) ? Math.abs(average - priorAverage) / Math.max(average, priorAverage) : 0;
  const confidence = (count: number) => count >= 10 ? "very sure" : count >= 6 ? "fairly sure" : "early sign";
  const comparePeriods = Math.min(measured.length, prior.length) >= 3;
  return (
    <section className="an-findings">
      <h2>What the data shows <span>Average {metric} per post{platform === "all" && ", which leaves out Bluesky"}</span></h2>
      <ul>
        {comparePeriods && (
          <li>
            <strong>{metric === "likes" ? "Likes" : "Impressions"} per post are {gap < .2 ? "about level with" : `${average > priorAverage ? "up" : "down"} ${priorAverage ? `${Math.round(Math.abs(average / priorAverage - 1) * 100)}% ` : ""}on`} the period before</strong>
            <p>{fmt(average)} a post now, {fmt(priorAverage)} before</p>
            <small>{measured.length} posts against {prior.length} · {confidence(Math.min(measured.length, prior.length))}</small>
          </li>
        )}
        {takeaways.map((finding) => {
          const { dimension, best, worst, bestValue, worstValue, clear } = finding;
          const count = (key: string) => measured.filter((post) => groupKey(post, dimension) === key).length;
          const bestName = groupLabel(dimension, best);
          const worstName = groupLabel(dimension, worst);
          return (
            <li key={dimension}>
              <strong>{clear ? `${bestName} leads ${worstName} in impressions per post` : `No clear difference by ${dimension}`}</strong>
              <p>{bestName} averages {fmt(bestValue)} impressions per post, {worstName} {fmt(worstValue)}</p>
              <small>{count(best)} posts against {count(worst)} · {finding.sure ?? confidence(Math.min(count(best), count(worst)))}</small>
            </li>
          );
        })}
      </ul>
      {!takeaways.length && <p className="an-muted">{platform === "bluesky"
        ? "Bluesky does not report impressions for group comparisons."
        : "Too few measured posts to compare groups. A group needs three."}</p>}
    </section>
  );
}

type Sort = { key: "label" | Metric; descending: boolean };

function rowsFor(posts: Post[], dimension: Dimension, sort: Sort) {
  const groups = new Map<string, Post[]>();
  for (const post of posts) {
    const key = groupKey(post, dimension);
    const group = groups.get(key);
    if (group) group.push(post);
    else groups.set(key, [post]);
  }
  const rows = Array.from(groups, ([key, group]) => ({
    key, label: dimension === "post" ? group[0].title : groupLabel(dimension, key),
    post: dimension === "post" ? group[0] : undefined, values: measure(group),
  }));
  return rows.sort((a, b) => {
    const { key, descending } = sort;
    const left = key === "label" ? (a.post ? Date.parse(a.post.sentAt) : a.label) : a.values[key];
    const right = key === "label" ? (b.post ? Date.parse(b.post.sentAt) : b.label) : b.values[key];
    if (left === right) return 0;
    if (left === null) return 1;
    if (right === null) return -1;
    const order = typeof left === "number" && typeof right === "number" ? left - right : String(left).localeCompare(String(right));
    return descending ? -order : order;
  });
}

export function AnalyticsView({ data, range, onRange, platform, onPlatform, networks, pending, failed, onWentOut }: {
  data: MediaAnalyticsDTO;
  range: Range;
  onRange(range: Range): void;
  platform: string;
  onPlatform(platform: string): void;
  networks: Platform[];
  pending?: boolean;
  /* Shown in place of the results when this selection didn't load. */
  failed?: ReactNode;
  onWentOut?(): void;
}) {
  const [dimension, setDimension] = useState<Dimension>("post");
  const [metric, setMetric] = useState<Metric>("impressions");
  const [sort, setSort] = useState<Sort>({ key: "label", descending: true });
  const [exportFailed, setExportFailed] = useState(false);
  const [showAllPosts, setShowAllPosts] = useState(false);
  const posts = data.posts.filter((post) => platform === "all" || post.platform === platform);
  const current = posts.filter((post) => post.period === "this");
  const previous = posts.filter((post) => post.period === "before");
  const now = measure(current);
  const before = measure(previous);
  const rows = rowsFor(current, dimension, sort);
  const isPosts = dimension === "post";
  const fields = METRICS.filter(([key]) => !isPosts || key !== "posts");
  const showPostControl = isPosts && rows.length > 8;
  const visibleRows = isPosts && !showAllPosts ? rows.slice(0, 8) : rows;
  const days = (Date.parse(data.end) - Date.parse(data.start)) / DAY + 1;
  const rowHeading = DIMENSIONS.find(([key]) => key === dimension)![1];
  const turn = (key: Sort["key"]) => setSort({ key, descending: sort.key === key ? !sort.descending : key !== "label" });

  function exportView(kind: "posts" | "table", file: "csv" | "xlsx") {
    const postFields = METRICS.filter(([key]) => key !== "posts");
    const postRows: Cell[][] = [
      ["Date", "Network", "Post", "Format", ...postFields.map(([, label]) => label), "Link"],
      ...current.map((post) => [
        post.sentAt, networkName(post.platform), post.title, formatName(post.format),
        ...postFields.map(([key]) => metricValue([post], key)), post.url,
      ]),
    ];
    const tableRows: Cell[][] = [
      [rowHeading, ...fields.map(([, label]) => label)],
      [isPosts ? `This period (${current.length} posts)` : "This period", ...fields.map(([key]) => now[key])],
      [isPosts ? `The period before (${previous.length} posts)` : "The period before", ...fields.map(([key]) => before[key])],
      [isPosts ? `Change (${current.length - previous.length} posts)` : "Change", ...fields.map(([key]) => deltaLabel(key, now[key], before[key])?.text ?? null)],
      ...rows.map((row) => [row.label, ...fields.map(([key]) => row.values[key])]),
    ];
    const cells = kind === "posts" ? postRows : tableRows;
    const filename = `encore-${platform}-${data.start}-to-${data.end}-${kind}.${file}`;
    const saved = file === "csv" ? download(filename, new TextEncoder().encode(`\uFEFF${toCsv(cells)}`), "text/csv;charset=utf-8")
      : download(filename, toXlsx([{ name: kind === "posts" ? "Posts" : "Table", rows: cells }]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
    setExportFailed(!saved);
  }

  return (
    <section aria-label="Insights" className="an-root">
      <header className="an-head">
        <h1>Insights</h1>
        <div className="an-tools">
          {onWentOut && <button type="button" className="an-went-out" onClick={onWentOut}>Everything that went out <span aria-hidden="true">↗</span></button>}
          {!failed && <details className="an-export">
            <summary className="an-button">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M12 4.5v11m-4.5-4 4.5 4.5 4.5-4.5M5 19.5h14" />
              </svg>
              Export
            </summary>
            <div className="an-export-pop">
              <h2>Export this view</h2>
              {pending ? <p>Nothing to export until this view has loaded.</p> : <>
                <p>{current.length} posts · {dateSpan(data.start, data.end)} · {platform === "all" ? "all networks" : networkName(platform)}</p>
                {([["posts", "Posts", "One row a post, every metric"], ["table", "Table", "The rows and totals shown below"]] as const).map(([kind, label, description]) => (
                  <div className="an-export-row" key={kind}>
                    <span><strong>{label}</strong>{description}</span>
                    <button className="an-button" type="button" aria-label={`Download ${label} CSV`} onClick={() => exportView(kind, "csv")}>CSV</button>
                    <button className="an-button" type="button" aria-label={`Download ${label} Excel`} onClick={() => exportView(kind, "xlsx")}>Excel</button>
                  </div>
                ))}
              </>}
              {exportFailed && <p role="alert">Couldn’t download the file. Try again.</p>}
            </div>
          </details>}
        </div>
      </header>
      <div className="an-filters">
        <div role="group" aria-label="Range" className="an-seg">
          {([7, 30, 90] as const).map((days) => <button key={days} type="button" aria-pressed={"days" in range && range.days === days} onClick={() => onRange({ days })}>{days} days</button>)}
          <button type="button" aria-pressed={"from" in range} onClick={() => { if ("days" in range) onRange({ from: data.start, to: data.end }); }}>Custom</button>
        </div>
        <div role="group" aria-label="Network" className="an-seg">
          <button type="button" aria-pressed={platform === "all"} onClick={() => onPlatform("all")}>All networks</button>
          {networks.map((id) => <button type="button" key={id} aria-pressed={platform === id} onClick={() => onPlatform(id)}><span aria-hidden="true"><PlatformMark platform={id} size={15} /></span>{networkName(id)}</button>)}
        </div>
      </div>
      {"from" in range && <div className="an-custom">
        <label>From <input type="date" value={range.from} onChange={(event) => onRange({ ...range, from: event.target.value })} /></label>
        <label>To <input type="date" value={range.to} onChange={(event) => onRange({ ...range, to: event.target.value })} /></label>
      </div>}
      {failed ? failed : pending ? <p className="an-scope" role="status">{"from" in range && !usableRange(range.from, range.to) ? "Choose a date range of up to 366 days." : "Loading analytics…"}</p> : <>
        <p className="an-scope">{dateSpan(data.start, data.end)}, against the {days} days before ({date(data.priorStart)} to {date(data.priorEnd)}) · {current.length} posts</p>
        <div className="an-seg" role="group" aria-label="Chart metric">
          {METRICS.map(([key, label]) => <button type="button" key={key} aria-pressed={metric === key} onClick={() => setMetric(key)}>{label}</button>)}
        </div>
        <Chart start={data.start} days={days} posts={current} metric={metric} now={now[metric]} before={before[metric]} prior={previous} />
        <Findings current={current} previous={previous} takeaways={data.takeaways} platform={platform} />
        <div className="an-rows-by">
          <span>Rows</span>
          <div role="group" aria-label="Rows by" className="an-seg">
            {DIMENSIONS.map(([key, label]) => <button type="button" key={key} aria-pressed={dimension === key} onClick={() => setDimension(key)}>{label}</button>)}
          </div>
          <small>Press a column heading to sort</small>
        </div>
        <div className={isPosts ? "an-table-scroll an-post-table" : "an-table-scroll"} tabIndex={0} role="region" aria-label="Analytics table">
          <table className="an-table" aria-label={`Analytics by ${rowHeading.toLowerCase()}`}>
            <thead>
              <tr>
                {([["label", isPosts ? "Post" : rowHeading], ...fields] as const).map(([key, label]) =>
                  <th scope="col" key={key} data-metric={key} aria-sort={sort.key === key ? (sort.descending ? "descending" : "ascending") : undefined}>
                    <button type="button" onClick={() => turn(key)}>{label}{sort.key === key && <span aria-hidden="true">{sort.descending ? " ↓" : " ↑"}</span>}</button>
                  </th>)}
              </tr>
              <tr className="an-total"><th scope="row">This period{isPosts && <small>{current.length} posts</small>}</th>{fields.map(([key]) => <td key={key}>{fmt(now[key], key)}</td>)}</tr>
              <tr className="an-total"><th scope="row">The period before{isPosts && <small>{previous.length} posts</small>}</th>{fields.map(([key]) => <td key={key}>{fmt(before[key], key)}</td>)}</tr>
              <tr className="an-total"><th scope="row">Change{isPosts && <small><Delta metric="posts" now={current.length} before={previous.length} />{current.length !== previous.length && " posts"}</small>}</th>{fields.map(([key]) => <td key={key}><Delta metric={key} now={now[key]} before={before[key]} /></td>)}</tr>
            </thead>
            <tbody>
              {visibleRows.map(({ key, label, post, values }) => (
                <tr key={key}>
                  <th scope="row">
                    {(post || dimension === "network") && <PlatformMark platform={(post?.platform ?? key) as Platform} size={15} />}
                    <span>
                      {post?.url ? <a href={post.url} {...LIVE_POST_LINK}>{label}</a> : <strong title={label}>{label}</strong>}
                      {post && <small>{date(calendarDay(post.sentAt))} · {formatName(post.format)}</small>}
                    </span>
                  </th>
                  {fields.map(([field]) => <td key={field}>{fmt(values[field], field)}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {showPostControl && (
          <button className="an-button an-show-posts" type="button" aria-expanded={showAllPosts} onClick={() => setShowAllPosts(!showAllPosts)}>
            {showAllPosts ? "Show fewer posts" : `Show all ${rows.length} posts`}
          </button>
        )}
        <p className="an-foot">Engagement is likes, reposts and replies as a share of impressions. Bluesky does not report impressions and only LinkedIn reports clicks.</p>
      </>}
    </section>
  );
}
