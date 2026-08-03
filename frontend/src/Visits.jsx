import { CalendarPlus } from "lucide-react";
import { Pill } from "./ui.jsx";

// The patient's visits on the home page: the next one as an appointment slip, then every visit.
// `starts_at` is the hospital's clock time with no time zone, so the browser reads it as its own local time
// and shows that same clock time, wherever the patient is.

const VISIT = { NEW: "New visit", FOLLOW_UP: "Follow-up" };

// What happened at a past visit, once staff have recorded it: [pill tone, label].
// A past visit still CONFIRMED has not been recorded yet, so it gets no pill.
const OUTCOME = { COMPLETED: ["neutral", "Completed"], NO_SHOW: ["neutral", "Missed"] };

const thisYear = new Date().getFullYear();

// The year only when it isn't this one.
function yearOf(date) {
  return date.getFullYear() === thisYear ? undefined : "numeric";
}

function clockTime(date) {
  return date.toLocaleTimeString("en-GB", { hour: "numeric", minute: "2-digit", hour12: true });
}

// "Today", "Tomorrow" or "In 5 days": whole calendar days from today to the visit.
function countdown(date) {
  const day = new Date(date).setHours(0, 0, 0, 0);
  const today = new Date().setHours(0, 0, 0, 0);
  const days = Math.round((day - today) / 86_400_000);
  if (days <= 0) return "Today";
  return days === 1 ? "Tomorrow" : `In ${days} days`;
}

// The next visit, or a way to book one when there is none.
export function NextVisit({ visit, onBook }) {
  if (!visit) {
    return (
      <section className="slip slip-empty" aria-labelledby="next-visit">
        <h2 id="next-visit">No visits booked</h2>
        <p>Tell us what you need and we'll find a time that suits you.</p>
        <button type="button" className="btn btn-secondary" onClick={onBook}>
          <CalendarPlus aria-hidden="true" />
          Book a visit
        </button>
      </section>
    );
  }
  const date = new Date(visit.starts_at);
  return (
    <section className="slip" aria-labelledby="next-visit">
      <div className="slip-main">
        <div className="slip-top">
          <h2 id="next-visit">Next appointment</h2>
          <span className="slip-when">{countdown(date)}</span>
        </div>
        <p className="slip-day">
          {date.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long", year: yearOf(date) })}
        </p>
        <p className="slip-time mono">{clockTime(date)}</p>
      </div>
      <div className="slip-stub">
        <div>
          <p className="slip-dept">{visit.department}</p>
          <p>{visit.doctor}</p>
        </div>
        <div className="slip-ref">
          <p>{VISIT[visit.visit_type]}</p>
          <p className="mono">APT-{visit.id}</p>
        </div>
      </div>
    </section>
  );
}

function VisitRow({ visit, past }) {
  const date = new Date(visit.starts_at);
  const outcome = past ? OUTCOME[visit.status] : null;
  return (
    <li className={past ? "agenda-row past" : "agenda-row"}>
      <time className="leaf" dateTime={visit.starts_at}>
        <small>{date.toLocaleDateString("en-GB", { weekday: "short" })}</small>
        <strong>{date.getDate()}</strong>
        <small>{date.toLocaleDateString("en-GB", { month: "short", year: yearOf(date) })}</small>
      </time>
      <div>
        <p className="agenda-title">{visit.department}</p>
        <p>{visit.doctor}</p>
        <p>
          <span className="mono">{clockTime(date)}</span> · {VISIT[visit.visit_type]} ·{" "}
          <span className="mono">APT-{visit.id}</span>
        </p>
      </div>
      {outcome && <Pill tone={outcome[0]}>{outcome[1]}</Pill>}
    </li>
  );
}

function VisitGroup({ title, visits, empty, past = false }) {
  return (
    <div className="agenda-group">
      <h3>
        {title} <span className="count">{visits.length}</span>
      </h3>
      {visits.length === 0 ? (
        <p className="muted">{empty}</p>
      ) : (
        <ul className="agenda-list">
          {visits.map((visit) => (
            <VisitRow key={visit.id} visit={visit} past={past} />
          ))}
        </ul>
      )}
    </div>
  );
}

// Every visit: upcoming soonest first, past latest first, each group with its count.
export function VisitAgenda({ upcoming, past }) {
  return (
    <section className="agenda" aria-labelledby="your-visits">
      <h2 id="your-visits">Your visits</h2>
      <VisitGroup title="Coming up" visits={upcoming} empty="Nothing booked yet." />
      <VisitGroup title="Past" visits={past} empty="No past visits yet." past />
    </section>
  );
}
