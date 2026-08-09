import { Check, TriangleAlert } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { api } from "../api.js";
import PatientLayout from "../PatientLayout.jsx";
import { RunStatus } from "../ui.jsx";

// What the patient is told for each status. Only the saved status is shown, never guessed progress.
const NEXT_STEP = {
  RUNNING: ["Checking your request", "We're working on your request."],
  WAITING_PATIENT_INPUT: ["Waiting for you", "We need an answer from you to go on."],
  WAITING_APPROVAL: ["With the hospital team", "A staff member needs to approve the next step."],
  ESCALATED: ["Handed to the hospital team", "A staff member will contact you."],
  COMPLETED: ["Done", "Your request is complete."],
  FAILED: ["Something went wrong", "Something went wrong on our side. Our team has been told and will try again."],
  CANCELLED: ["Cancelled", "This request was cancelled."],
};

// A clinical question is declined: AgentCare never advises on medicines or diagnoses.
const DECLINED = [
  "We can't answer this here",
  "Questions about medicines, doses or a diagnosis need a doctor. Send a new request to book a visit, and a doctor can help.",
];

const VISIT = { NEW: "a new visit", FOLLOW_UP: "a follow-up visit" };

// The words for what a status question found: each visit's type and status, what each request asked
// for, and where it stands.
const VISIT_TYPE = { NEW: "New visit", FOLLOW_UP: "Follow-up" };
const VISIT_STATUS = {
  CONFIRMED: "Confirmed", CANCELLED: "Cancelled", RESCHEDULED: "Moved", COMPLETED: "Completed", NO_SHOW: "Missed",
};
const ASKED_FOR = {
  BOOK: "booking", RESCHEDULE: "change of time", CANCEL: "cancellation", DOCUMENTS_ONLY: "documents", STATUS: "question",
};
const REQUEST_STATUS = {
  RUNNING: "We're working on it",
  WAITING_PATIENT_INPUT: "Waiting for you to pick a time",
  WAITING_APPROVAL: "With the hospital team",
  ESCALATED: "With the hospital team",
  FAILED: "Something went wrong, our team will try again",
  COMPLETED: "Done",
  CANCELLED: "Cancelled",
};

// What each document type is called on screen.
const DOCUMENT_NAMES = {
  ECG: "ECG", BLOOD_TEST: "Blood test", LIPID_PROFILE: "Lipid profile", IMAGING: "X-ray or scan",
  DISCHARGE_SUMMARY: "Discharge summary", PRESCRIPTION: "Prescription", REFERRAL: "Referral letter",
  ID_PROOF: "ID proof", INSURANCE: "Insurance card", OTHER: "Other document",
};

// What the patient is told about a file just uploaded, and how each file sent reads in the list.
const UPLOADED = { RECEIVED: "Received, we'll check it.", DUPLICATE: "You've already sent this file." };
const FILE_STATUS = { RECEIVED: "Received", DUPLICATE: "Already sent" };

// "Mon 30 Nov" and "9:30 am". Slot times come in hospital time with no time zone, so the browser
// reads them as its own local time and shows the hospital's clock time, wherever the patient is.
function slotDay(iso) {
  return new Date(iso).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
}
function slotTime(iso) {
  return new Date(iso).toLocaleTimeString("en-GB", { hour: "numeric", minute: "2-digit", hour12: true });
}

// "on Sat 21 Nov", or "from Mon 23 Nov to Fri 27 Nov": the days the patient asked for.
function askedDays(run) {
  const from = slotDay(`${run.asked_from}T00:00`);
  if (!run.asked_to || run.asked_to === run.asked_from) return `on ${from}`;
  return `from ${from} to ${slotDay(`${run.asked_to}T00:00`)}`;
}

// Where the request was sent, once routing has decided; otherwise null.
function sentTo(run) {
  if (!run.department) return null;
  if (run.changed_to_new) {
    return [
      `Sent to ${run.department}`,
      `You haven't visited ${run.department} with us before, so we'll register this as a new visit.`,
    ];
  }
  return [`Sent to ${run.department}`, `The ${run.department} team has your request for ${VISIT[run.visit_type]}.`];
}

// The times found for a booking, once the appointment step has looked; otherwise null.
function timesStep(run) {
  if (run.no_slots) {
    return ["No free times", "We couldn't find a free time in the next few weeks. Please call the front desk."];
  }
  if (run.appointment) return ["You're booked", "We've saved this visit to your record."];
  if (run.status !== "WAITING_PATIENT_INPUT") return null;
  if (run.offered_slots.length === 0) {
    return ["Those times have gone", "The times we found have been booked since. Please send your request again."];
  }
  const holding = "We're holding them for you for a short while.";
  if (!run.exact_match) return ["Choose a time", `Nothing is free ${askedDays(run)}, so these are the nearest free times. ${holding}`];
  return ["Choose a time", `These ${run.department} times are free. ${holding}`];
}

// What a status question found, once answered; otherwise null.
function statusStep(run) {
  const answer = run.status_answer;
  if (!answer) return null;
  if (!answer.nothing_matched) return ["What we found", "These match your question."];
  if (answer.visits.length === 0 && answer.requests.length === 0) {
    return ["What we found", "You have no upcoming visits or open requests."];
  }
  return [
    "What we found",
    "We couldn't find a visit or request that matches your question. Here's what's coming up.",
  ];
}

// "Cardiology booking", or "Booking" before a department was chosen.
function askedFor(request) {
  const what = ASKED_FOR[request.intent] ?? "request";
  return request.department ? `${request.department} ${what}` : what[0].toUpperCase() + what.slice(1);
}

// Where a request stands now. A waiting request whose times have all gone reads as its own page does.
function requestStatus(request) {
  if (request.status === "WAITING_PATIENT_INPUT" && !request.still_open) return "Those times have gone";
  return REQUEST_STATUS[request.status] ?? request.status;
}

// The visits and requests a status question found, each group hidden when empty.
function StatusFound({ answer }) {
  return (
    <div className="stack found">
      {answer.visits.length > 0 && (
        <div>
          <h3>Your visits</h3>
          <ul>
            {answer.visits.map((visit) => (
              <li key={visit.id}>
                <strong>
                  {slotDay(visit.starts_at)}, {slotTime(visit.starts_at)}
                </strong>{" "}
                · {visit.department} · {VISIT_TYPE[visit.visit_type]} · {visit.doctor}{" "}
                <span className="muted">· {VISIT_STATUS[visit.status] ?? visit.status}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {answer.requests.length > 0 && (
        <div>
          <h3>Your requests</h3>
          <ul>
            {answer.requests.map((request) => (
              <li key={request.id}>
                <Link to={`/patient/requests/${request.id}`} className="mono">
                  WR-{request.id}
                </Link>{" "}
                {askedFor(request)}{" "}
                <span className="muted">· {requestStatus(request)}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

// The title and text of the step the request is at now.
function nextStep(run) {
  if (run.stuck) return ["Taking longer than usual", "Something held up your request. Our team will look at it."];
  if (run.safety === "CLINICAL_ADVICE") return DECLINED;
  return statusStep(run) ?? timesStep(run) ?? sentTo(run) ?? NEXT_STEP[run.status] ?? [run.status, ""];
}

// "10:38" for today, "14 Nov 10:38" for an earlier day, in the browser's time zone.
function savedAt(iso) {
  const date = new Date(iso);
  const time = date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  if (date.toDateString() === new Date().toDateString()) return time;
  return `${date.toLocaleDateString("en-GB", { day: "2-digit", month: "short" })} ${time}`;
}

// One request and its status. Keyed by the request's id, so opening another request starts afresh:
// nothing picked, sent or failed on one request shows on the next.
export default function PatientRequestPage() {
  const { id } = useParams();
  return <PatientRequest key={id} id={id} />;
}

function PatientRequest({ id }) {
  const [run, setRun] = useState(null);
  const [error, setError] = useState("");
  const [chosen, setChosen] = useState(null); // the slot id the patient picked
  const [booking, setBooking] = useState(false);
  const [bookError, setBookError] = useState("");
  const [sentSlot, setSentSlot] = useState(null); // the slot id handed over for booking by the last pick
  const [uploading, setUploading] = useState(false);
  const [uploadNotice, setUploadNotice] = useState("");
  const [uploadError, setUploadError] = useState("");

  function load() {
    api(`/api/patient/requests/${id}`).then(setRun, (e) => setError(e.message));
  }

  // Hand the time picked over for booking. Then load the request again: it is booked in the background,
  // and the page checks again until it shows the booking, or the times still open if it was taken meanwhile.
  function confirm(event, slot) {
    event.preventDefault();
    setBooking(true);
    setBookError("");
    setSentSlot(null);
    api(`/api/patient/requests/${id}/reply`, { method: "POST", body: { slot_id: slot.id } })
      .then(() => setSentSlot(slot.id))
      .catch((e) => setBookError(e.message))
      .finally(() => {
        setBooking(false);
        load();
      });
  }

  // Send the file picked. Then load the request again, so the list of files sent shows it.
  function upload(event) {
    event.preventDefault();
    const form = event.currentTarget;
    setUploading(true);
    setUploadNotice("");
    setUploadError("");
    api(`/api/patient/requests/${id}/documents`, { method: "POST", body: new FormData(form) })
      .then((document) => {
        setUploadNotice(UPLOADED[document.status]);
        form.reset();
      })
      .catch((e) => setUploadError(e.message))
      .finally(() => {
        setUploading(false);
        load();
      });
  }

  useEffect(load, [id]);

  // The workflow runs in the background: while it does, check again every 2 seconds. A stuck run waits for staff.
  useEffect(() => {
    if (run?.status !== "RUNNING" || run.stuck) return;
    const timer = setTimeout(load, 2000);
    return () => clearTimeout(timer);
  }, [run]);

  const another = (
    <p className="center">
      <Link to="/patient">Send another request</Link>
    </p>
  );

  if (error) {
    return (
      <PatientLayout title="Your request">
        <p className="error" role="alert">
          {error}
        </p>
        {another}
      </PatientLayout>
    );
  }
  if (run === null) return <PatientLayout title="Your request" />;

  const [stepTitle, stepText] = nextStep(run);
  const finished = run.status === "COMPLETED";
  // Once times have been looked for, where the request was sent shows as a done step before them.
  const routed = timesStep(run) && sentTo(run);
  // The time picked, or the first (best) one until the patient picks.
  const picked = run.offered_slots.find((slot) => slot.id === chosen) ?? run.offered_slots[0];
  const saved = run.appointment;
  // The time handed over was taken before it could be booked: the request waits again, without it.
  const sentTaken =
    run.status === "WAITING_PATIENT_INPUT" && sentSlot !== null && !run.offered_slots.some((slot) => slot.id === sentSlot);

  return (
    <PatientLayout title="Your request" subtitle={`WR-${run.id}`}>
      <title>{`Request WR-${run.id} - AgentCare`}</title>
      {run.safety === "EMERGENCY" && (
        <section className="emergency" role="alert">
          <TriangleAlert aria-hidden="true" />
          <div className="stack">
            <h2>Call 112 now</h2>
            <p>
              What you describe may be an emergency. Don't wait for a booking: call 112 or go to the nearest emergency
              department. Our staff have been alerted.
            </p>
            <a className="btn btn-urgent" href="tel:112">
              Call 112
            </a>
          </div>
        </section>
      )}
      <section className="card">
        <div className="request-head">
          <RunStatus status={run.status} />
          <span className="mono muted">sent {savedAt(run.created_at)}</span>
        </div>
        <p className="quote">“{run.request_text}”</p>
      </section>
      <ol className="steps">
        <li className="done">
          <span className="marker">
            <Check aria-hidden="true" />
          </span>
          <div>
            <h2>Request received</h2>
            <p className="mono">
              WR-{run.id} · saved {savedAt(run.created_at)}
            </p>
          </div>
        </li>
        {routed && (
          <li className="done">
            <span className="marker">
              <Check aria-hidden="true" />
            </span>
            <div>
              <h2>{routed[0]}</h2>
              <p>{routed[1]}</p>
            </div>
          </li>
        )}
        <li className={finished ? "done" : "active"}>
          <span className="marker">{finished && <Check aria-hidden="true" />}</span>
          <div>
            <h2>{stepTitle}</h2>
            <p>{stepText}</p>
            {picked && (
              <form className="stack choose" onSubmit={(event) => confirm(event, picked)}>
                <div className="slots" role="radiogroup" aria-label="Times offered">
                  {run.offered_slots.map((slot) => (
                    <label key={slot.id} className="slot">
                      <input
                        type="radio"
                        name="slot"
                        checked={slot.id === picked.id}
                        onChange={() => setChosen(slot.id)}
                      />
                      <span className="slot-day">{slotDay(slot.starts_at)}</span>
                      <span className="mono">{slotTime(slot.starts_at)}</span>
                      <span className="muted">{slot.doctor}</span>
                    </label>
                  ))}
                </div>
                {(bookError || sentTaken) && (
                  <p className="error" role="alert">
                    {bookError || "That time was just taken. Please pick another."}
                  </p>
                )}
                <button className="btn btn-primary" disabled={booking}>
                  Confirm {slotDay(picked.starts_at)}, {slotTime(picked.starts_at)}
                </button>
              </form>
            )}
            {saved && (
              <div className="booking">
                <strong>
                  {slotDay(saved.starts_at)}, {slotTime(saved.starts_at)}
                </strong>
                <span>
                  {saved.department} · {saved.doctor}
                </span>
                <span className="mono muted">
                  APT-{saved.id} · saved {savedAt(saved.created_at)}
                </span>
              </div>
            )}
            {run.status_answer && <StatusFound answer={run.status_answer} />}
          </div>
        </li>
      </ol>
      {run.missing_documents?.length > 0 && (
        <section className="card stack">
          <h2>Documents to bring</h2>
          <p>The {run.department} team needs these for your visit:</p>
          <ul>
            {run.missing_documents.map((doc) => (
              <li key={doc.document_type}>
                {DOCUMENT_NAMES[doc.document_type]}
                {doc.max_age_days ? `, dated in the last ${doc.max_age_days} days` : null}
              </li>
            ))}
          </ul>
          <form className="stack" onSubmit={upload}>
            <label>
              Send a copy (PDF, PNG or JPEG)
              <input type="file" name="file" accept="application/pdf,image/png,image/jpeg" required />
            </label>
            {uploadError && (
              <p className="error" role="alert">
                {uploadError}
              </p>
            )}
            <div role="status" className="live">
              {uploadNotice && <p className="notice">{uploadNotice}</p>}
            </div>
            <button className="btn btn-primary" disabled={uploading}>
              Upload
            </button>
          </form>
          {run.documents.length > 0 && (
            <>
              <p>Files you've sent:</p>
              <ul>
                {run.documents.map((doc) => (
                  <li key={doc.id}>
                    {doc.filename}{" "}
                    <span className="mono muted">
                      · {FILE_STATUS[doc.status] ?? doc.status} · {savedAt(doc.created_at)}
                    </span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}
      {another}
    </PatientLayout>
  );
}
