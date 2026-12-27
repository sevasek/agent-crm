// Page helpers extracted from inline <script> / onclick so CSP can stay
// script-src 'self' (no unsafe-inline). Each block no-ops if its nodes
// are not on the page.

(function () {
    var box = document.getElementById("is_company");
    if (!box) return;
    function syncCompanyFields() {
        var isCompany = box.checked;
        document.querySelectorAll(".js-person-only").forEach(function (el) {
            el.hidden = isCompany;
        });
        document.querySelectorAll(".js-company-only").forEach(function (el) {
            el.hidden = !isCompany;
        });
    }
    box.addEventListener("change", syncCompanyFields);
    syncCompanyFields();
})();

(function () {
    var partner = document.getElementById("partner_id");
    var parent = document.getElementById("parent_deal_id");
    if (!partner || !parent) return;
    function filterParents() {
        var pid = partner.value;
        Array.prototype.forEach.call(parent.options, function (opt) {
            if (!opt.value) { opt.hidden = false; return; }
            opt.hidden = !pid || opt.getAttribute("data-partner-id") !== pid;
            if (opt.hidden && opt.selected) parent.value = "";
        });
        Array.prototype.forEach.call(parent.getElementsByTagName("optgroup"), function (og) {
            var any = false;
            Array.prototype.forEach.call(og.getElementsByTagName("option"), function (opt) {
                if (!opt.hidden) any = true;
            });
            og.hidden = !any;
        });
    }
    partner.addEventListener("change", filterParents);
    filterParents();
})();

(function () {
    var partner = document.getElementById("partner_id");
    if (!partner || typeof TomSelect === "undefined") return;
    if (partner.tomselect) return;
    new TomSelect(partner, {
        plugins: ["dropdown_input"],
        allowEmptyOption: true,
        create: false,
        maxOptions: null,
        selectOnTab: true,
        placeholder: "Search partners\u2026"
    });
})();

// CSP blocks inline handlers, so templates use data- attributes instead.

// <select data-autosubmit> submits its form on change (in place of
// this.form.submit()). Pipeline selects also carry hx-trigger="change";
// let htmx handle those so we don't POST twice.
document.addEventListener("change", function (event) {
    var el = event.target;
    if (!el || el.tagName !== "SELECT" || !el.form) return;
    if (!el.hasAttribute("data-autosubmit")) return;
    if (el.hasAttribute("hx-post") && window.htmx) return;
    el.form.submit();
});

// <button data-confirm="..."> asks before submitting.
document.addEventListener("submit", function (event) {
    var btn = event.submitter;
    if (!btn) return;
    var message = btn.getAttribute("data-confirm");
    if (message === null) return;
    if (!window.confirm(message)) event.preventDefault();
});

// <input data-tag-suggest list="..."> holds comma-separated tags. A native
// datalist only matches the whole value, so prefix each suggestion with the
// tags already typed: the list then completes the tag being typed.
document.addEventListener("input", function (event) {
    var field = event.target;
    if (!field.hasAttribute || !field.hasAttribute("data-tag-suggest") || !field.list) return;
    var cut = field.value.lastIndexOf(",");
    var prefix = cut < 0 ? "" : field.value.slice(0, cut + 1).replace(/\s*$/, " ");
    var typed = prefix.split(",").map(function (t) { return t.trim(); });
    Array.prototype.forEach.call(field.list.options, function (option) {
        var tag = option.getAttribute("data-tag");
        option.value = prefix + tag;
        option.disabled = typed.indexOf(tag) !== -1;  // already in the list
    });
});

// <button data-copy-target="id"> copies that element's text.
document.addEventListener("click", function (event) {
    var btn = event.target.closest && event.target.closest("button[data-copy-target]");
    if (!btn) return;
    var source = document.getElementById(btn.getAttribute("data-copy-target"));
    if (source && navigator.clipboard) navigator.clipboard.writeText(source.textContent);
});

document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter") return;
    var field = event.target;
    if (!field || field.name !== "note" || !field.form) return;
    if (!field.form.classList.contains("call-outcome-form")) return;
    event.preventDefault();
});

// Messages, failed requests, and the question before Won and Lost. None of
// this depends on a page's markup: it works for any htmx request, and any
// request that sets a stage.
(function () {
    var region = document.getElementById("messages");
    var dialog = document.getElementById("confirm-move");
    if (!region || !dialog) return;

    // Screen readers announce text added to a live region, not text that was
    // there from the start, so the message goes in a moment later.
    function announce(message, role) {
        Array.prototype.forEach.call(region.children, function (box) { box.textContent = ""; });
        var dismiss = message.querySelector(".message-dismiss");
        dismiss.hidden = false;
        dismiss.addEventListener("click", function () { message.remove(); });
        window.clearTimeout(announce.timer);
        announce.timer = window.setTimeout(function () {
            region.querySelector("[role=" + role + "]").appendChild(message);
        }, 50);
    }

    function show(text, level, undo) {
        var message = document.getElementById("message-template").content.cloneNode(true).querySelector(".message");
        message.className = "message message-" + level;
        message.querySelector(".message-text").textContent = text;
        var form = message.querySelector(".message-undo");
        if (undo) form.elements.token.value = undo; else form.remove();
        announce(message, level === "error" ? "alert" : "status");
    }

    var first = region.querySelector(".message");
    if (first) announce(first, first.parentElement.getAttribute("role"));

    // The server's HX-Trigger header (app/routers/messages.py).
    document.addEventListener("crm:message", function (event) {
        show(event.detail.text, event.detail.level, event.detail.undo);
    });

    // Show what is really saved: the select's old value, and a dragged card
    // back in its column (the drag code listens for crm:put-back).
    function putBack(elt) {
        if (elt.tagName === "SELECT") {
            Array.prototype.forEach.call(elt.options, function (option) {
                option.selected = option.defaultSelected;
            });
        }
        elt.dispatchEvent(new CustomEvent("crm:put-back", { bubbles: true }));
    }

    var asking = null;  // the element whose request is waiting for an answer

    document.addEventListener("htmx:responseError", function (event) {
        var xhr = event.detail.xhr;
        var elt = event.detail.requestConfig.elt;  // detail.elt is the swap target
        if (xhr.getResponseHeader("X-Confirm-Move")) {
            asking = elt;
            dialog.firstElementChild.innerHTML = xhr.responseText;
            dialog.showModal();
            return;
        }
        putBack(elt);
        if (xhr.getResponseHeader("HX-Trigger")) return;  // the server said why
        show(xhr.status >= 500
            ? "The server had a problem, so that may not have been saved. Reload the page to check."
            : "The server refused that, so nothing was saved. Reload the page and try again.", "error");
    });
    document.addEventListener("htmx:sendError", function (event) {
        putBack(event.detail.requestConfig.elt);
        show("The server did not answer, so that may not have been saved. "
            + "Check your connection, then reload the page.", "error");
    });

    dialog.addEventListener("submit", function (event) {
        event.preventDefault();
        var elt = asking;
        var form = event.target;
        var values = {};
        new FormData(form).forEach(function (value, name) { values[name] = value; });
        asking = null;
        dialog.close();
        window.htmx.ajax("POST", form.getAttribute("action"), { source: elt, values: values });
    });
    dialog.addEventListener("click", function (event) {
        if (!event.target.closest("[data-cancel]")) return;
        event.preventDefault();
        dialog.close();
    });
    // Cancel and Escape both end here.
    dialog.addEventListener("close", function () {
        if (asking) putBack(asking);
        asking = null;
    });
})();

// Pipeline kanban: SortableJS drop → the same hx-post the stage <select>
// already uses (htmx-ext-sortable style). delayOnTouchOnly keeps board
// scrolling from stealing every mobile gesture.
(function () {
    function destStage(list) {
        var col = list && list.closest && list.closest(".pipeline-column");
        if (!col) return "";
        if (col.getAttribute("data-stage")) return col.getAttribute("data-stage");
        var id = col.id || "";
        if (id.indexOf("pipeline-col-") === 0) return id.slice("pipeline-col-".length);
        return "";
    }

    function postDrop(evt) {
        if (!evt || !evt.item) return;
        if (evt.to === evt.from && evt.oldIndex === evt.newIndex) return;
        var card = evt.item;
        var form = card.querySelector("form.stage-form");
        var select = card.querySelector("select[name=stage]");
        if (!form || !select) return;
        var stage = destStage(evt.to);
        if (!stage) return;
        if (!card.cameFrom) card.cameFrom = { stage: destStage(evt.from), index: evt.oldIndex };
        var pos = form.querySelector("input[name=position]");
        if (!pos) {
            pos = document.createElement("input");
            pos.type = "hidden";
            pos.name = "position";
            form.appendChild(pos);
        }
        pos.value = String(evt.newIndex);
        select.value = stage;
        if (window.htmx) {
            window.htmx.trigger(select, "change");
        } else {
            form.submit();
        }
    }

    // The move did not happen. Look the column up again: another card's move
    // may have redrawn it, with this card already in it.
    document.addEventListener("crm:put-back", function (event) {
        var card = event.target.closest(".pipeline-card");
        if (!card || !card.cameFrom) return;
        var from = card.cameFrom;
        delete card.cameFrom;
        var column = document.getElementById("pipeline-col-" + from.stage);
        var list = column && column.querySelector(".pipeline-card-list");
        if (!list) return;
        card.remove();
        if (list.querySelector('[data-deal-id="' + card.getAttribute("data-deal-id") + '"]')) return;
        list.insertBefore(card, list.children[from.index] || null);
    });

    function bindLists() {
        if (typeof Sortable === "undefined") return;
        document.querySelectorAll(".pipeline-card-list").forEach(function (list) {
            if (Sortable.get(list)) return;
            Sortable.create(list, {
                group: "pipeline",
                animation: 150,
                draggable: ".pipeline-card:not(.pipeline-card-lost)",
                filter: "select, a, button, input, textarea, label",
                preventOnFilter: false,
                forceFallback: true,
                fallbackTolerance: 3,
                fallbackOnBody: true,
                delay: 200,
                delayOnTouchOnly: true,
                touchStartThreshold: 8,
                emptyInsertThreshold: 24,
                ghostClass: "sortable-ghost",
                chosenClass: "sortable-chosen",
                dragClass: "sortable-drag",
                onEnd: postDrop
            });
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bindLists);
    } else {
        bindLists();
    }
    document.body.addEventListener("htmx:afterSwap", bindLists);
    // A drop's position input must not leak into a later dropdown submit:
    // the stage select posts the whole form, and a stale index would place
    // the card at an arbitrary slot in the destination column.
    document.addEventListener("htmx:afterRequest", function (evt) {
        var target = evt && evt.target;
        if (!target || !target.closest) return;
        var form = target.closest("form.stage-form");
        if (!form) return;
        var pos = form.querySelector("input[name=position]");
        if (pos) pos.remove();
    });
})();
