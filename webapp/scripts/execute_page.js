"use strict";

const UV = 10000, GRID = 128, SIZE = 320;

function recordAnswer(state, key, right, note) {
    Object.defineProperty(state, key, {
        value: {right: Boolean(right), note: String(note || "")},
        writable: true, enumerable: true, configurable: true,
    });
    return state;
}

function exportAnswers(state) {
    const clean = {};
    for (const key of Object.keys(state).sort()) recordAnswer(clean, key, state[key].right, state[key].note);
    return JSON.stringify(clean, null, 2);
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
    const colors = ["#55d9ff", "#a6ff7a", "#ff7ad9", "#ffe066", "#ffffff"];
    card.players.forEach((player, index) => {
        ctx.beginPath();
        ctx.strokeStyle = colors[index % colors.length];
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
    const answers = {};
    const articles = [...document.querySelectorAll("article[data-key]")];
    function count() {
        document.getElementById("answer-count").textContent =
            `${Object.keys(answers).length} of ${data.cards.length} cards answered`;
    }
    data.cards.forEach((card, index) => {
        const article = articles[index], canvas = article.querySelector("canvas");
        const note = article.querySelector(".note"), status = article.querySelector(".answer");
        function set(right) {
            recordAnswer(answers, card.key, right, note.value);
            status.textContent = right ? "Right" : "Wrong";
            count();
        }
        article.querySelector(".right").addEventListener("click", () => set(true));
        article.querySelector(".wrong").addEventListener("click", () => set(false));
        note.addEventListener("input", () => {
            if (Object.hasOwn(answers, card.key)) recordAnswer(answers, card.key, answers[card.key].right, note.value);
        });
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
if (typeof module !== "undefined") module.exports = {recordAnswer, exportAnswers};
