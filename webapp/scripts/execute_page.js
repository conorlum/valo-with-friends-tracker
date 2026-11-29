"use strict";

const UV = 10000, GRID = 128, SIZE = 320;
const ANSWERS_KEY = "valo-execute:answers:v1", NOTES_KEY = "valo-execute:notes:v1";
let COLORS = ["#55d9ff", "#a6ff7a", "#ff7ad9", "#ffe066", "#ffffff"];

function recordAnswer(state, key, right, note) {
    Object.defineProperty(state, key, {
        value: {right: Boolean(right), note: String(note || "")},
        writable: true, enumerable: true, configurable: true,
    });
    return state;
}

function recordNote(state, key, note) {
    Object.defineProperty(state, key, {value: String(note || ""), writable: true, enumerable: true, configurable: true});
    return state;
}

function exportAnswers(state) {
    const clean = {};
    for (const key of Object.keys(state).sort()) recordAnswer(clean, key, state[key].right, state[key].note);
    return JSON.stringify(clean, null, 2);
}

function readJson(storage, key) {
    try {
        const parsed = JSON.parse(storage.getItem(key));
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
    } catch (_) { /* Storage may be unavailable, full or contain invalid JSON. */ }
    return {};
}

function loadAnswers(storage, key) {
    const state = {};
    for (const [answerKey, answer] of Object.entries(readJson(storage, key))) {
        if (answer && typeof answer === "object" && typeof answer.right === "boolean") {
            recordAnswer(state, answerKey, answer.right, answer.note);
        }
    }
    return state;
}

function loadNotes(storage, key) {
    const state = {};
    for (const [noteKey, note] of Object.entries(readJson(storage, key))) {
        if (typeof note === "string") recordNote(state, noteKey, note);
    }
    return state;
}

function saveAnswers(storage, key, state) {
    try {
        storage.setItem(key, exportAnswers(state));
        return true;
    } catch (_) {
        return false;
    }
}

function saveNotes(storage, key, state) {
    try {
        const clean = {};
        for (const noteKey of Object.keys(state).sort()) recordNote(clean, noteKey, state[noteKey]);
        storage.setItem(key, JSON.stringify(clean));
        return true;
    } catch (_) {
        return false;
    }
}

function drawCells(ctx, cells, fill) {
    const w = SIZE / GRID;
    ctx.fillStyle = fill;
    for (const cell of cells) ctx.fillRect((cell % GRID) * w, Math.floor(cell / GRID) * w, w, w);
}

function sketch(canvas, card, image) {
    const ctx = canvas.getContext("2d");
    const xy = (u, v) => [u / UV * SIZE, v / UV * SIZE];
    ctx.fillStyle = "#0a1018";
    ctx.fillRect(0, 0, SIZE, SIZE);
    // The PNG covers the same 0..10000 square as u, v. Never rotate it.
    if (image && image.complete && image.naturalWidth) ctx.drawImage(image, 0, 0, SIZE, SIZE);
    drawCells(ctx, card.region_cells, "rgba(80,160,255,0.45)");
    for (const choke of card.chokes) drawCells(ctx, choke.cells, "rgba(255,170,60,0.6)");
    card.players.forEach((player, index) => {
        ctx.beginPath();
        ctx.strokeStyle = COLORS[index % COLORS.length];
        ctx.lineWidth = 2;
        player.path.forEach(([, u, v], i) => ctx[i ? "lineTo" : "moveTo"](...xy(u, v)));
        ctx.stroke();
    });
    ctx.font = "11px system-ui";
    for (const spot of card.util) {
        const [x, y] = xy(spot.u, spot.v);
        ctx.beginPath();
        ctx.fillStyle = "#fff";
        ctx.arc(x, y, 4, 0, 2 * Math.PI);
        ctx.fill();
        ctx.fillText(`${spot.kind} ${spot.t.toFixed(1)}s`, x + 6, y - 4);
    }
}

function initCheckPage() {
    const data = JSON.parse(document.getElementById("check-data").textContent);
    if (Array.isArray(data.colors) && data.colors.length) COLORS = data.colors;
    let storage = null;
    try { storage = window.localStorage; } catch (_) { /* File pages can deny storage. */ }
    const known = new Set(data.cards.map(card => card.key));
    const answers = {}, notes = loadNotes(storage, NOTES_KEY);
    for (const [key, answer] of Object.entries(loadAnswers(storage, ANSWERS_KEY))) {
        if (known.has(key)) recordAnswer(answers, key, answer.right, answer.note);
    }
    const articles = [...document.querySelectorAll("article[data-key]")];
    function count() {
        const n = data.cards.filter(card => Object.hasOwn(answers, card.key)).length;
        document.getElementById("answer-count").textContent = `${n} of ${data.cards.length} cards answered`;
    }
    data.cards.forEach((card, index) => {
        const article = articles[index], canvas = article.querySelector("canvas");
        const note = article.querySelector(".note"), status = article.querySelector(".answer");
        function show() {
            status.textContent = Object.hasOwn(answers, card.key) ? (answers[card.key].right ? "Right" : "Wrong")
                                                                   : "Unanswered";
        }
        function set(right) {
            recordAnswer(answers, card.key, right, note.value);
            recordNote(notes, card.key, note.value);
            saveAnswers(storage, ANSWERS_KEY, answers);
            saveNotes(storage, NOTES_KEY, notes);
            show();
            count();
        }
        article.querySelector(".right").addEventListener("click", () => set(true));
        article.querySelector(".wrong").addEventListener("click", () => set(false));
        note.addEventListener("input", () => {
            recordNote(notes, card.key, note.value);
            saveNotes(storage, NOTES_KEY, notes);
            if (Object.hasOwn(answers, card.key)) {
                recordAnswer(answers, card.key, answers[card.key].right, note.value);
                saveAnswers(storage, ANSWERS_KEY, answers);
            }
        });
        if (Object.hasOwn(answers, card.key)) note.value = answers[card.key].note;
        else if (Object.hasOwn(notes, card.key)) note.value = notes[card.key];
        show();
        sketch(canvas, card, null);
        if (card.map) {
            const image = new Image();
            image.onload = () => sketch(canvas, card, image);
            image.src = card.map;
        }
    });
    count();
    document.getElementById("export").addEventListener("click", () => {
        const url = URL.createObjectURL(new Blob([exportAnswers(answers)], {type: "application/json"}));
        const link = document.createElement("a");
        link.href = url;
        link.download = "answers.json";
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
}

if (typeof document !== "undefined") initCheckPage();
if (typeof module !== "undefined") module.exports = {
    recordAnswer, recordNote, exportAnswers, loadAnswers, loadNotes, saveAnswers, saveNotes,
};
