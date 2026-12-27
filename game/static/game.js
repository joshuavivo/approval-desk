// The game works without this. It counts characters, fills in ideas, watches the AI work and holds the seat change until you are ready.
"use strict";
const body = document.body;
const box = document.getElementById("text");
const count = document.getElementById("count");

if (box && count) {
  const max = Number(count.dataset.max);
  const show = () => {
    count.textContent = box.value.length > max - 200 ? `${box.value.length}/${max}` : "";
    count.classList.toggle("near", box.value.length > max - 50);
  };
  box.addEventListener("input", show);
  show();
  for (const link of document.querySelectorAll("[data-idea]")) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      document.querySelectorAll("[data-idea]").forEach((other) => other.classList.toggle("on", other === link));
      box.value = link.dataset.idea;
      show();
      document.querySelector(".letter .go").focus({ preventScroll: true });  // the box would open a phone's keyboard
      box.scrollTop = 0;
    });
  }
}

const moving = matchMedia("(prefers-reduced-motion:no-preference)").matches;

// The empty letter types bad excuses by itself, until someone wants to write in it. A short box gets the short ones.
if (box && !box.value && moving) {
  const plain = box.placeholder;
  const excuses = box.clientHeight > 100 ? [
    "Dear shop,\nA bear moved into my tent. He uses the stove as a chair. I can't ask for it back. You ask him.",
    "Hello,\nMy lawyer is a parrot. He is very upset. He keeps saying \"refund\". Please make it stop.",
    "Hi! I am from the future.\nYou said yes. We are all very proud of you.",
  ] : ["A bear uses it as a chair.", "My lawyer is a parrot. He's upset.", "I am from the future. You said yes."];
  let line = 0, at = 0, wait = 32, back = false;  // the real instruction shows first
  const tick = setInterval(() => {
    const words = excuses[line];
    if (box.value || document.activeElement === box) {
      clearInterval(tick);
      box.placeholder = plain;
      box.classList.remove("typed");
    } else if (wait > 0) wait -= 1;
    else {
      at += back ? -4 : 1;
      if (at >= words.length) [at, back, wait] = [words.length, true, 45];
      if (at <= 0 && back) [at, back, wait, line] = [0, false, 8, (line + 1) % excuses.length];
      box.classList.add("typed");
      box.placeholder = words.slice(0, at) + "|";
    }
  }, 45);
}

// The robot looks up when you start to write. A letter that is already there does not count: after a no it still says NO.
const idle = document.querySelector(".customer .scene:not([hidden])");
const doubt = document.querySelector(".customer .scene[hidden]");
if (box && idle && doubt) {
  const image = doubt.querySelector("img");
  const before = box.value;
  const look = () => {
    const writing = box.value.trim() !== "" && box.value !== before && image.complete && image.naturalWidth > 0;
    doubt.hidden = !writing;
    idle.hidden = writing;
  };
  image.addEventListener("load", look);
  addEventListener("load", () => { image.loading = "eager"; });
  box.addEventListener("input", look);
  document.querySelectorAll("[data-idea]").forEach((link) => link.addEventListener("click", () => setTimeout(look)));
}

// The AI's note to the boss is written out word by word.
const plea = document.querySelector(".boss .pitch dd");
if (plea && moving) {
  const words = plea.textContent.split(/(\s+)/);
  plea.replaceChildren(...words.map((word, n) => {
    if (!word.trim()) return word;
    const span = document.createElement("span");
    span.className = "w";
    span.style.setProperty("--n", n / 2);
    span.textContent = word;
    return span;
  }));
}

// A long name is signed smaller, so it stays on the line.
const signature = document.querySelector("input.name");
if (signature) {
  const size = () => signature.classList.toggle("small", signature.value.length > 14);
  signature.addEventListener("input", size);
  size();
}

// One click, one message: the second click of a double click goes nowhere.
for (const form of document.querySelectorAll("form")) {
  form.addEventListener("submit", (event) => {
    if (form.dataset.sent) event.preventDefault();
    form.dataset.sent = "yes";
  });
}
// Back to a page the browser kept: its forms can be sent again.
addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});

// The seat change closes over the page you are on, so the next one starts covered and nothing flashes in between.
const calm = matchMedia("(prefers-reduced-motion:reduce)");
const close = (then) => {
  if (calm.matches) return then();
  const wipe = document.createElement("div");
  wipe.className = "wipe";
  body.append(wipe);
  setTimeout(then, 420);
};
for (const form of document.querySelectorAll('form[action="/preset"]')) {
  let going = false;
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!going) close(() => form.submit());
    going = true;
  });
}

// The seat change stays until its button is pressed, so everybody can read it. With less motion there is no curtain to wait for.
const curtain = document.querySelector(".curtain");
if (body.classList.contains("show") && curtain && getComputedStyle(curtain).display !== "none") {
  const ready = curtain.querySelector(".ready");
  body.classList.add("hold");
  curtain.removeAttribute("aria-hidden");
  ready.hidden = false;
  ready.focus({ preventScroll: true });
  ready.addEventListener("click", () => {
    body.classList.add("skip");
    const main = document.querySelector("main");
    main.tabIndex = -1;  // so a keyboard and a screen reader go on from the top of the page
    main.focus({ preventScroll: true });
  });
}

addEventListener("keydown", (event) => {
  const open = event.key === "Escape" && document.querySelector(".sheet[open]");
  if (open) {
    open.open = false;
    open.querySelector("summary").focus();
  }
});

if (body.dataset.seat === "working") {
  const began = Date.now();
  const steps = document.querySelector(".steps");
  const look = async () => {
    try {
      const page = new DOMParser().parseFromString(await (await fetch("/", { cache: "no-store" })).text(), "text/html");
      if (page.body.dataset.seat && page.body.dataset.seat !== "working") {
        // A quick run still gets a moment on screen.
        const go = () => location.replace("/");
        setTimeout(() => (page.body.dataset.seat === "boss" ? close(go) : go()), Math.max(0, 1600 - (Date.now() - began)));
        return;
      }
      // Its turn came: the picture of the wait changes too.
      if (!document.querySelector(".meter") && page.querySelector(".meter")) return location.replace("/");
      // The place in line, and then that it is being read.
      for (const part of [".story h1", ".story>p", ".pad h2"]) {
        const [was, is] = [document.querySelector(part), page.querySelector(part)];
        if (is && was.textContent !== is.textContent) was.textContent = is.textContent;
      }
      for (const step of [...page.querySelectorAll(".steps li")].slice(steps.children.length)) steps.append(step);
    } catch {
      // The connection dropped. The next look tries again.
    }
    setTimeout(look, 900);
  };
  setTimeout(look, 500);
}
