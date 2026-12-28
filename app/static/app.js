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
    var picker = new TomSelect(partner, {
        plugins: ["dropdown_input"],
        allowEmptyOption: true,
        create: false,
        maxOptions: null,
        selectOnTab: true,
        placeholder: "Search partners\u2026"
    });
    // Tom Select hides the real select, so carry its error state across, to the
    // closed control and to the search box that takes focus when it opens.
    // The search box has no name of its own: give it the control's label.
    var search = picker.control_input;
    ["aria-invalid", "aria-describedby"].forEach(function (name) {
        var value = partner.getAttribute(name);
        if (!value) return;
        picker.focus_node.setAttribute(name, value);
        search.setAttribute(name, value);
    });
    var label = picker.focus_node.getAttribute("aria-labelledby");
    if (label) search.setAttribute("aria-labelledby", label);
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

// Whether a field differs from what the server sent.
function isEdited(el) {
    if (el.type === "checkbox" || el.type === "radio") return el.checked !== el.defaultChecked;
    if (el.multiple && el.options) {
        return Array.prototype.some.call(el.options, function (o) { return o.selected !== o.defaultSelected; });
    }
    if (el.tagName !== "SELECT") return "defaultValue" in el && el.value !== el.defaultValue;
    var saved = Array.prototype.filter.call(el.options, function (o) { return o.defaultSelected; }).pop();
    return el.selectedIndex !== (saved ? saved.index : 0);
}

// A menu or filter used while the page was still loading: nothing was listening
// yet, so report the change again. htmx starts listening on this same event,
// just before this runs. These fields are all autocomplete="off", or the browser
// could fill in an old value after a reload, and that would be sent as a choice.
document.addEventListener("DOMContentLoaded", function () {
    function changed(el) { el.dispatchEvent(new Event("change", { bubbles: true })); }
    Array.prototype.filter.call(document.querySelectorAll("select[data-autosubmit]"), isEdited).forEach(changed);
    var filters = document.querySelector("form.list-filters");
    // Text still being typed reports its own change when the person is done.
    var missed = filters && Array.prototype.find.call(filters.elements, function (el) {
        return isEdited(el) && !(el === document.activeElement && el.matches("input:not([type=checkbox], [type=radio])"));
    });
    if (missed) changed(missed);
});

// <button data-confirm="..."> asks before submitting.
document.addEventListener("submit", function (event) {
    var btn = event.submitter;
    if (!btn) return;
    var message = btn.getAttribute("data-confirm");
    if (message === null) return;
    if (!window.confirm(message)) event.preventDefault();
});

// <form data-warn-unsaved>: a page can hold several forms. The browser asks
// before one of them, or a link, throws away what was typed in another. The
// value "rejected" marks a form that came back with an error: its fields start
// out with text that is not saved.
function unsavedText(submitted) {
    function edited(form) {
        if (form.getAttribute("data-warn-unsaved") === "rejected") return true;
        return Array.prototype.some.call(form.elements, isEdited);
    }
    return Array.prototype.some.call(document.querySelectorAll("form[data-warn-unsaved]"), function (form) {
        return form !== submitted && edited(form);
    });
}
(function () {
    var submitted = null;
    var calling = false;  // Chromium fires beforeunload for these links too, but the page stays
    document.addEventListener("click", function (event) {
        calling = !!event.target.closest('a[href^="tel:"], a[href^="mailto:"]');
        if (calling) window.setTimeout(function () { calling = false; }, 1000);
    });
    document.addEventListener("submit", function (event) { submitted = event.target; });
    window.addEventListener("beforeunload", function (event) {
        if (calling) return;
        if (unsavedText(submitted)) event.preventDefault();
        submitted = null;
    });
})();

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

// A second click on a call outcome, landing just after the first one redrew the
// list, would log another call, often for another deal: the rows have moved.
(function () {
    var redrawn = -Infinity;
    var told;  // the redraw that a message was shown for
    function note() { redrawn = performance.now(); }
    document.addEventListener("crm:redrawn", note);
    document.addEventListener("htmx:afterSwap", function (event) {
        if (event.target.querySelector(".call-outcome-form")) note();
    });
    document.addEventListener("click", function (event) {
        if (!event.target.closest(".call-outcome-form button")) return;
        if (performance.now() - redrawn > 700) return;
        event.preventDefault();
        if (event.detail > 1) return;  // a plain double-click
        if (told === redrawn) return;
        told = redrawn;
        document.dispatchEvent(new CustomEvent("crm:message", { detail: {
            text: "The list had just changed, so that click was ignored. Click again if you meant it.", level: "error"
        } }));
    });
    // Holding Enter down on an outcome.
    document.addEventListener("keydown", function (event) {
        if (event.repeat && event.key === "Enter" && event.target.closest(".call-outcome-form")) event.preventDefault();
    });
})();

// Messages, failed requests, and the question before Won and Lost. None of
// this depends on a page's markup: it works for any htmx request, and any
// request that sets a stage.
(function () {
    var region = document.getElementById("messages");
    var dialog = document.getElementById("confirm-move");
    if (!region || !dialog || !window.htmx) return;

    // Screen readers announce text added to a live region, not text that was
    // there from the start, so the message goes in a moment later. Messages
    // from requests made close together stack up, so none hides another.
    var fresh = true;  // the next message starts over
    function announce(message, role) {
        if (fresh) Array.prototype.forEach.call(region.children, function (box) { box.textContent = ""; });
        fresh = false;
        var dismiss = message.querySelector(".message-dismiss");
        dismiss.hidden = false;
        dismiss.addEventListener("click", function () { message.remove(); });
        window.setTimeout(function () {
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

    Array.prototype.map.call(region.querySelectorAll(".message"), function (message) {
        return [message, message.parentElement.getAttribute("role")];
    }).forEach(function (pair) { announce(pair[0], pair[1]); });

    // The server's HX-Trigger header (app/routers/messages.py).
    document.addEventListener("crm:message", function (event) {
        show(event.detail.text, event.detail.level, event.detail.undo);
    });

    // Show what is really saved: the select's old value, and a dragged card
    // back in its column (the drag code listens for crm:put-back).
    function putBack(elt) {
        var note = elt.elements && elt.elements.note;
        if (note) note.defaultValue = "";  // not sent after all: unsaved text again
        if (elt.tagName === "SELECT") {
            Array.prototype.forEach.call(elt.options, function (option) {
                option.selected = option.defaultSelected;
            });
        }
        document.dispatchEvent(new CustomEvent("crm:put-back", { detail: { elt: elt } }));
    }

    // htmx POSTs go out one at a time, and a Won or Lost question counts as
    // part of its request. A response can redraw the element that another
    // request came from, and htmx reports nothing for an element that is gone.
    // So a job keeps its own copy of the values, and finds its element again
    // when its turn comes.
    var jobs = [];
    var current = null;   // the job being sent
    var asking = null;    // the job whose question is open
    var sending = false;  // our own htmx.ajax call, not a new action
    var goTo = "";        // HX-Redirect, followed once every job is done
    var stay = false;     // a job failed since the queue was last empty: stay, so it can be read

    document.addEventListener("htmx:confirm", function (event) {
        if (sending || event.detail.verb !== "post") return;
        event.preventDefault();
        if (!current && !asking && !jobs.length) fresh = true;
        var job = {
            elt: event.detail.elt,
            path: event.detail.path,
            values: Object.assign({}, window.htmx.values(event.detail.elt, "post"))
        };
        if (repeats(job)) return;
        jobs.push(job);
        // On its way, so no longer unsaved text that a redraw must keep.
        var note = job.elt.elements && job.elt.elements.note;
        if (note) note.defaultValue = note.value;
        tellSaving(true);
        next();
    });

    // For code that redraws a part of the page itself: not while a change is being saved.
    function tellSaving(saving) {
        document.dispatchEvent(new CustomEvent("crm:saving", { detail: saving }));
    }

    // A double-click. One call has one outcome, whichever button came second.
    // A dropdown never repeats: it only fires when a deal was really moved.
    function repeats(job) {
        if (job.elt.tagName === "SELECT") return false;
        var same = [asking || current].concat(jobs).filter(function (other) {
            return other && other.path === job.path;
        });
        if (/\/call-outcome$/.test(job.path)) return same.length > 0;
        return same.some(function (other) {
            return JSON.stringify(other.values) === JSON.stringify(job.values);
        });
    }

    // The job's element as it is on the page now, or null. Its hidden fields
    // tell apart forms that post to the same URL, such as a deal's tags.
    function findElement(job) {
        if (job.elt.isConnected) return job.elt;
        var found = Array.prototype.find.call(document.querySelectorAll("[hx-post]"), function (elt) {
            if (elt.getAttribute("hx-post") !== job.path) return false;
            var hidden = (elt.form || elt).querySelectorAll("input[type=hidden]");
            return Array.prototype.every.call(hidden, function (input) {
                return input.name === "csrf_token" || input.value === job.values[input.name];
            });
        });
        if (!found) return null;
        var note = found.elements && found.elements.note;
        if (note && !note.value) note.defaultValue = note.value = job.values.note || "";
        return found;
    }

    function next() {
        if (current || asking) return;
        var job = jobs.shift();
        if (!job) {
            if (goTo && (stay || unsavedText())) show("Your other changes were saved. Reload the page to see them.", "success");
            else if (goTo) window.location.href = goTo;
            goTo = "";
            stay = false;
            tellSaving(false);
            return;
        }
        var elt = findElement(job);
        if (!elt) {
            putBack(job.elt);  // a dragged card, gone with the column it was dropped in
            elt = findElement(job);
        }
        if (!elt) {
            notSent(job);
            next();
            return;
        }
        job.elt = elt;
        current = job;
        sending = true;
        var sent = window.htmx.ajax("POST", job.path, { source: elt, values: job.values });
        sending = false;
        function done() {
            if (current !== job) return;
            current = null;
            next();
        }
        sent.then(done, done);
    }

    // "the change to Jane Doe", for a job or htmx's requestConfig.
    function theChange(job) {
        var record = job.elt.closest("[data-record]");
        return "the change to " + (record ? record.getAttribute("data-record") : "deal #" + job.path.match(/\d+/));
    }

    function notSent(job) {
        stay = true;
        putBack(job.elt);
        show("Not saved: " + theChange(job) + ". The page changed before it was sent. Try again."
            + (job.values.note ? " Your note was: " + job.values.note : ""), "error");
    }

    window.addEventListener("beforeunload", function (event) {
        if (jobs.length) event.preventDefault();  // not sent yet
    });
    // The person left anyway. Back can bring this same page to life again.
    window.addEventListener("pagehide", function () { jobs.splice(0).forEach(notSent); });

    document.addEventListener("htmx:beforeOnLoad", function (event) {
        var url = event.detail.xhr.getResponseHeader("HX-Redirect");
        if (!url) return;
        event.preventDefault();
        goTo = url;
        // Show what was sent, now saved, and go back to it if a later move fails.
        // The dropdown itself may already show a move that is still waiting.
        var elt = event.detail.requestConfig.elt;
        if (elt.tagName !== "SELECT") return;
        var saved = current.values.stage;
        Array.prototype.forEach.call(elt.options, function (option) {
            option.defaultSelected = option.selected = option.value === saved;
        });
    });

    document.addEventListener("htmx:responseError", function (event) {
        var xhr = event.detail.xhr;
        if (xhr.getResponseHeader("X-Confirm-Move")) {
            asking = current;
            dialog.firstElementChild.innerHTML = xhr.responseText;
            dialog.showModal();
            return;
        }
        failed(event, xhr.getResponseHeader("HX-Trigger") ? "" : xhr.status >= 500
            ? "The server had a problem, so " + theChange(event.detail.requestConfig) + " may not have been saved. Reload the page to check."
            : "The server refused " + theChange(event.detail.requestConfig) + ", so nothing was saved. Reload the page and try again.");
    });
    // sendAbort: the browser gave up on the request, as when the person presses Stop.
    ["htmx:sendError", "htmx:timeout", "htmx:sendAbort"].forEach(function (name) {
        document.addEventListener(name, function (event) {
            failed(event, "The server did not answer, so " + theChange(event.detail.requestConfig)
                + " may not have been saved. "
                + "Check your connection, then reload the page.");
        });
    });
    // An empty text means the server's own message is already shown.
    function failed(event, text) {
        putBack(event.detail.requestConfig.elt);
        stay = true;
        if (text) show(text, "error");
    }
    // Without a limit, one stuck request would hold up the rest for good.
    window.htmx.config.timeout = 60000;

    dialog.addEventListener("submit", function (event) {
        event.preventDefault();
        var values = {};
        new FormData(event.target).forEach(function (value, name) { values[name] = value; });
        jobs.unshift({ elt: asking.elt, path: asking.path, values: values });
        asking = null;
        dialog.close();
        next();
    });
    dialog.addEventListener("click", function (event) {
        if (!event.target.closest("[data-cancel]")) return;
        event.preventDefault();
        dialog.close();
    });
    // Cancel and Escape both end here. An answer has already cleared `asking`.
    dialog.addEventListener("close", function () {
        if (!asking || dialog.open) return;
        putBack(asking.elt);
        asking = null;
        next();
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
        if (!card.cameFrom) card.cameFrom = { stage: destStage(evt.from), order: evt.from.savedOrder };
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
            window.htmx.trigger(select, "change");  // reads the form straight away
            pos.remove();  // a later dropdown change must append, not reuse this slot
        } else {
            form.submit();
        }
    }

    // The move did not happen. Look the column up again: another card's move
    // may have redrawn it, with this card already in it.
    document.addEventListener("crm:put-back", function (event) {
        var card = event.detail.elt.closest(".pipeline-card");
        if (!card || !card.cameFrom) return;
        var from = card.cameFrom;
        delete card.cameFrom;
        var column = document.getElementById("pipeline-col-" + from.stage);
        var list = column && column.querySelector(".pipeline-card-list");
        if (!list) return;
        card.remove();
        if (document.querySelector('.pipeline-card[data-deal-id="' + card.getAttribute("data-deal-id") + '"]')) return;
        // Below the nearest card that was above it and has not been moved itself.
        // Its old index would be wrong if a card above it was moved first.
        var above = null;
        from.order.slice(0, from.order.indexOf(card.getAttribute("data-deal-id"))).forEach(function (id) {
            var other = list.querySelector('.pipeline-card[data-deal-id="' + id + '"]');
            if (other && !other.cameFrom) above = other;
        });
        list.insertBefore(card, above ? above.nextElementSibling : list.firstElementChild);
        window.htmx.process(card);  // htmx lets go of a card that was redrawn away
    });

    var bound = [];
    function bindLists() {
        if (typeof Sortable === "undefined") return;
        document.querySelectorAll(".pipeline-card-list").forEach(function (list) {
            if (Sortable.get(list)) return;
            // The order the server sent: a moved column comes back as a new list.
            list.savedOrder = Array.prototype.map.call(list.children, function (card) {
                return card.getAttribute("data-deal-id");
            });
            bound.push(Sortable.create(list, {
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
            }));
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bindLists);
    } else {
        bindLists();
    }
    document.body.addEventListener("htmx:afterSwap", bindLists);
    document.addEventListener("crm:redrawn", function () {
        // SortableJS holds on to every list, so let go of the ones redrawn away.
        // Only here: a live refresh never comes during a drag, and this would end one.
        bound = bound.filter(function (sortable) { return sortable.el.isConnected || sortable.destroy(); });
        bindLists();
    });

    // A redrawn column keeps its scroll position, and a card moved by keyboard
    // stays in view with the focus on it.
    var scrolled = {};
    document.addEventListener("htmx:oobBeforeSwap", function (event) {
        var list = event.detail.target.querySelector(".pipeline-card-list");
        if (list) scrolled[event.detail.target.id] = list.scrollTop;
    });
    document.addEventListener("htmx:afterSettle", function () {
        Object.keys(scrolled).forEach(function (id) {
            var list = document.querySelector("#" + CSS.escape(id) + " .pipeline-card-list");
            if (list) list.scrollTop = scrolled[id];
        });
        scrolled = {};
        // After the message is in (see announce): it takes some of the board's height.
        window.setTimeout(function () {
            var menu = document.activeElement;
            if (!menu.matches(".stage-menu:focus-visible")) return;
            menu.closest(".pipeline-card").scrollIntoView({ block: "nearest", inline: "nearest" });
        }, 60);
    });

    // Keys that would pick another stage while the menu is closed, and so move
    // the deal at once, open the menu instead.
    document.addEventListener("keydown", function (event) {
        var menu = event.target;
        if (!menu.matches || !menu.matches(".stage-menu") || !menu.showPicker) return;
        if (event.ctrlKey || event.metaKey || event.altKey || event.key === " ") return;
        if (event.key.length > 1 && !/^(Arrow|Home$|End$|Page)/.test(event.key)) return;
        event.preventDefault();
        menu.showPicker();
    });
})();

// The part of a page marked data-live="<version>" (the board, the call list)
// is redrawn without losing typed text, the focus or a column's scroll
// position. That happens when an action's answer replaces it, and every 20
// seconds if the database has changed: the server answers 204 when it has not
// (live_version in app/routers/admin.py). Records in it carry data-deal-id.
//
// Checks go on while the person is busy, and only the redraw waits. So the form
// tokens stay valid, and the notice line can say that the page is waiting. Only
// a save stops the checks, and with it an open Won or Lost question.
(function () {
    function live() { return document.querySelector("[data-live]"); }
    if (!live() || !window.htmx) return;

    // A control is found again by its record and its place in it.
    function controls(record) {
        return Array.prototype.slice.call(record.querySelectorAll(
            "a, button:not(noscript *), select, input:not([type=hidden]), textarea"));
    }
    function find(place, root) {
        var record = root.querySelector('[data-deal-id="' + place.id + '"]');
        return record && controls(record)[place.index];
    }
    function remember() {
        var root = live();
        var kept = { root: root, typed: [], scrolled: {}, focus: null };
        var active = document.activeElement;
        if (root.contains(active)) {
            kept.focus = { elt: active };
            if (active.matches("input, textarea")) kept.focus.caret = [active.selectionStart, active.selectionEnd];
        }
        root.querySelectorAll("[data-deal-id]").forEach(function (record) {
            controls(record).forEach(function (elt, index) {
                var place = { id: record.getAttribute("data-deal-id"), index: index };
                if (elt === active) Object.assign(kept.focus, place);
                if (elt.matches("input, textarea") && elt.value !== elt.defaultValue) {
                    kept.typed.push(Object.assign(place, { value: elt.value, name: record.getAttribute("data-record") }));
                }
            });
        });
        root.querySelectorAll(".pipeline-card-list").forEach(function (list) {
            kept.scrolled[list.parentElement.id] = list.scrollTop;
        });
        return kept;
    }
    // Returns the typed texts that have no place any more.
    function restore(kept) {
        var root = live();
        var focus = kept.focus;
        Object.keys(kept.scrolled).forEach(function (id) {
            var list = root.querySelector("#" + CSS.escape(id) + " .pipeline-card-list");
            if (list) list.scrollTop = kept.scrolled[id];
        });
        var homeless = kept.typed.filter(function (place) {
            var elt = find(place, root);
            if (elt && elt.value !== place.value) elt.value = place.value;
            return !elt;
        });
        if (focus && !focus.elt.isConnected) {
            root.tabIndex = -1;  // where Tab goes on from if the record has gone
            var elt = focus.id && find(focus, root) || root;
            elt.focus({ preventScroll: true });
            if (focus.caret && elt !== root) elt.setSelectionRange(focus.caret[0], focus.caret[1]);
        }
        return homeless;
    }

    // Each column or table as the server last sent it, so that one that has not
    // changed is left alone. The form token is different every time.
    function asSent(parts, token) {
        return parts.map(function (part) {
            return token ? part.outerHTML.split(token.value).join("") : part.outerHTML;
        });
    }
    function children(root) { return Array.prototype.slice.call(root.children); }
    function parse(html) { return new DOMParser().parseFromString(html, "text/html"); }
    var shown = asSent(children(live()), live().querySelector("[name=csrf_token]"));

    // An action's answer replaces the whole part, or some columns of it.
    var replacing = null;
    document.addEventListener("htmx:beforeSwap", function (event) {
        if (!event.detail.shouldSwap) return;
        var answer = parse(event.detail.serverResponse);
        var fresh = answer.querySelector("[data-live]");
        var token = answer.querySelector("[name=csrf_token]");
        if (fresh) shown = asSent(children(fresh), token);
        answer.querySelectorAll("[hx-swap-oob]").forEach(function (part) {
            part.removeAttribute("hx-swap-oob");
            var index = children(live()).findIndex(function (old) { return old.id === part.id; });
            if (index >= 0) shown[index] = asSent([part], token)[0];
        });
        if (event.detail.target === live()) replacing = remember();
    });
    document.addEventListener("htmx:afterSwap", function () {
        if (!replacing) return;
        var homeless = restore(replacing);
        replacing = null;
        homeless.forEach(function (place) {
            document.dispatchEvent(new CustomEvent("crm:message", { detail: {
                text: place.name + " is no longer on this list. Your note was not logged: " + place.value, level: "error"
            } }));
        });
    });

    var request = null;   // the one on its way
    var failures = 0;     // in a row
    var held = 0;         // checks in a row that found a change and could not show it
    var saving = false;
    var pressed = false;  // main mouse button or finger down: a click, a drag or a scroll
    var recheck = false;  // look again after the next action: the page may be out of date

    var status = document.getElementById("live-notice");
    function say(text) {
        if (status.textContent !== text) status.textContent = text;
    }

    // Text selected in the live part. A selection that only touches its edge, as
    // after a triple-click on the line above, has none.
    function selects() {
        var selection = window.getSelection();
        if (selection.isCollapsed) return false;
        var part = selection.getRangeAt(0).cloneRange();
        var all = document.createRange();
        all.selectNodeContents(live());
        if (part.compareBoundaryPoints(Range.START_TO_START, all) < 0) part.setStart(all.startContainer, all.startOffset);
        if (part.compareBoundaryPoints(Range.END_TO_END, all) > 0) part.setEnd(all.endContainer, all.endOffset);
        return part.toString().trim() !== "";
    }

    // Redrawing now would get in the way. (Not asked during a save or its
    // question: that drops the check.) A menu that was used keeps the focus
    // after it closes; without :open there is no telling, so it counts as open.
    var tellsOpen = CSS.supports("selector(:open)");
    function busy() {
        var active = document.activeElement;
        return pressed || selects() || document.querySelector(".sortable-chosen")
            || live().contains(active) && active.matches(
                "input, textarea, " + (tellsOpen ? "select:open" : "select"));
    }

    function stop() {
        if (request) request.abort();
        request = null;
    }
    function failed() {
        failures += 1;  // a restart of the server is over before the third
        if (failures >= 3) say("The server does not answer, so this page may be out of date. It is trying again.");
    }

    // The cards or rows in a part. A drag that failed may have left one out of place.
    function order(part) {
        return Array.prototype.map.call(part.querySelectorAll("[data-deal-id]"), function (record) {
            return record.getAttribute("data-deal-id");
        }).join();
    }

    // Every form on the page gets the answer's token, also where nothing is redrawn.
    function renewTokens(token) {
        [document, document.getElementById("message-template").content].forEach(function (place) {
            place.querySelectorAll("[name=csrf_token]").forEach(function (input) { input.value = token; });
            place.querySelectorAll("[data-csrf]").forEach(function (link) { link.setAttribute("data-csrf", token); });
        });
    }

    // Returns what the notice line should say.
    function redraw(html) {
        var answer = parse(html);
        var fresh = answer.querySelector("[data-live]");
        if (!fresh) throw new Error("not this page");
        var token = answer.querySelector("[name=csrf_token]");
        renewTokens(token.value);
        var root = live();
        var parts = children(fresh);
        var sent = asSent(parts, token);
        var changed = parts.map(function (part, index) {
            var old = root.children[index];
            return !old || sent[index] !== shown[index] || order(old) !== order(part);
        });
        if (changed.indexOf(true) >= 0 || root.children.length > parts.length) {
            var kept = remember();
            var homeless = kept.typed.find(function (place) { return !find(place, fresh); });
            recheck = !!homeless || !!busy();
            if (homeless) return homeless.name + " is no longer on this list. Log or clear the note to update it.";
            if (recheck) {
                held += 1;
                return held < 3 ? "" : "This page has changed, but waits for you to finish: leave the note, "
                    + "the menu or the card you are on, or click elsewhere to clear selected text.";
            }
            parts.forEach(function (part, index) {
                if (!changed[index]) return;
                var old = root.children[index];
                if (old) old.replaceWith(part); else root.append(part);
                window.htmx.process(part);
            });
            while (root.children.length > parts.length) root.lastElementChild.remove();
            shown = sent;
            restore(kept);
            document.dispatchEvent(new CustomEvent("crm:redrawn"));
        }
        held = 0;
        root.setAttribute("data-live", fresh.getAttribute("data-live"));
        return "";
    }

    function check() {
        if (request || saving || document.hidden) return;
        var mine = request = new AbortController();
        // Not through htmx: this is no action of the person's, so it must not
        // wait in the queue or show the messages of a failed save.
        fetch(window.location.href, {
            headers: { "HX-Request": "true", "X-Live-Version": live().getAttribute("data-live") },
            redirect: "manual", cache: "no-store", signal: mine.signal
        }).then(function (response) {
            if (response.type === "opaqueredirect") return null;  // to the login page
            if (!response.ok) throw new Error(response.status);
            return response.text();
        }).then(function (html) {
            if (request !== mine) return;
            request = null;
            if (html === null) {
                failures = 0;
                say("You are signed out, so this page is no longer updated. Reload the page to sign in.");
                return;
            }
            var notice = html && redraw(html);  // empty: nothing has changed
            if (!html) held = 0;
            failures = 0;
            say(notice);
        }).catch(function () {
            if (mine.signal.aborted) return;
            request = null;
            failed();
        });
    }

    window.setInterval(function () {
        if (request) {  // no answer since the last time
            stop();
            failed();
        }
        check();
    }, 20000);
    document.addEventListener("visibilitychange", check);
    document.addEventListener("crm:put-back", function () { recheck = true; });
    document.addEventListener("crm:saving", function (event) {
        saving = event.detail;
        stop();  // its answer may be older than the change
        if (saving || !recheck) return;
        recheck = false;
        check();
    });
    // Touch has its own events: a scroll by finger ends its pointer events early.
    // A context menu takes the release, so the page may never hear of that.
    ["pointerdown", "pointermove", "pointerup", "pointercancel", "contextmenu"].forEach(function (name) {
        document.addEventListener(name, function (event) {
            if (event.pointerType === "touch") return;
            if (name === "pointermove") pressed = pressed && event.buttons > 0;
            else pressed = name === "pointerdown" && event.button === 0;
        }, true);
    });
    // The end of a touch goes to the element it began on, even if that has been
    // redrawn away, so listen there.
    function touch(event) { pressed = event.touches.length > 0; }
    document.addEventListener("touchstart", function (event) {
        touch(event);
        event.target.addEventListener("touchend", touch);
        event.target.addEventListener("touchcancel", touch);
    }, { capture: true, passive: true });
})();

// Definitions > Stages: drag a row by its handle to reorder. The hidden
// #stage-order form saves the whole order. One save at a time: a second drag
// waits for the answer, so a failed one can go back to an order that was saved.
(function () {
    var rows = document.getElementById("stage-rows");
    var form = document.getElementById("stage-order");
    if (!rows || typeof Sortable === "undefined" || !window.htmx) return;
    var saved;
    var list = Sortable.create(rows, {
        handle: ".drag-handle",
        animation: 150,
        ghostClass: "sortable-ghost",
        onEnd: function () {
            var order = list.toArray();
            if (order.join() === saved.join()) return;
            list.option("disabled", true);
            form.elements.order.value = order.join();
            window.htmx.trigger(form, "submit");  // on success the page reloads
        }
    });
    saved = list.toArray();
    document.addEventListener("crm:put-back", function (event) {
        if (event.detail.elt !== form) return;
        list.sort(saved);
        list.option("disabled", false);
    });
    rows.querySelectorAll(".drag-handle").forEach(function (handle) { handle.hidden = false; });
})();

// The search box in the bar (_search_box.html): htmx puts the results page's
// list in the panel; this opens and closes it and handles the keys.
(function () {
    var form = document.getElementById("site-search");
    if (!form) return;
    var input = form.elements.q;
    var panel = form.querySelector(".search-panel");
    var status = form.querySelector("[role=status]");
    var closed = true;       // by Escape or by leaving, until the next edit
    var wasInside = false;   // focus was on a result that is being replaced

    function inside() { return panel.contains(document.activeElement); }

    function show(open) {
        closed = !open;
        panel.hidden = closed || !input.value.trim() || !panel.children.length;
        if (panel.hidden) status.textContent = "";
    }
    function say(text) {
        if (!closed && input.value.trim()) status.textContent = text;
    }
    function fail(event) {
        event.stopPropagation();  // or the page says something was not saved
        var refocus = wasInside || inside();
        wasInside = false;
        panel.innerHTML = '<p class="search-count">Search did not answer. Press Enter to open the results page.</p>';
        show(!closed);
        if (refocus) input.focus();
        say(panel.textContent);
    }

    input.addEventListener("input", function () { show(true); });
    form.addEventListener("htmx:beforeSwap", function () { wasInside = inside(); });
    form.addEventListener("htmx:afterSwap", function (event) {
        var count = panel.querySelector(".search-count");
        // No list: the session has ended, and this was the login page.
        if (!panel.querySelector(".search-results")) return fail(event);
        show(!closed);
        if (wasInside) (panel.querySelector("a") || input).focus();
        wasInside = false;
        if (count) say(count.textContent);
    });
    ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (name) {
        form.addEventListener(name, fail);
    });
    // A newer search replaced this one.
    form.addEventListener("htmx:sendAbort", function (event) { event.stopPropagation(); });
    ["focusin", "pointerdown"].forEach(function (name) {
        document.addEventListener(name, function (event) {
            if (!form.contains(event.target)) show(false);
        });
    });

    form.addEventListener("keydown", function (event) {
        if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
        if (event.key === "Escape" && !panel.hidden) {
            event.preventDefault();  // or the browser also empties the box
            show(false);
            input.focus();
        } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            if (event.key === "ArrowDown" && panel.hidden) show(true);
            if (panel.hidden) return;
            var stops = [input].concat(Array.prototype.slice.call(panel.querySelectorAll("a")));
            var next = stops[stops.indexOf(document.activeElement) + (event.key === "ArrowDown" ? 1 : -1)];
            event.preventDefault();
            if (next) next.focus();
        }
    });

    // Ctrl+K anywhere (Cmd+K on a Mac, where Ctrl+K edits text), and / except
    // in a field.
    var mac = /Mac|iP/.test(navigator.platform);
    document.addEventListener("keydown", function (event) {
        if (event.defaultPrevented || event.isComposing || event.altKey) return;
        var plain = !event.ctrlKey && !event.metaKey;
        var command = mac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
        var slash = event.key === "/" && plain
            && !event.target.closest("input, select, textarea, [contenteditable], [role=combobox]");
        var ctrlK = (event.key === "k" || event.key === "K") && command && !event.shiftKey;
        if (!(slash || ctrlK) || document.querySelector("dialog[open]")) return;
        event.preventDefault();
        input.focus();
        input.select();
    });
})();

// The filters of a list page (admin/_list.html): htmx swaps the results in, so
// focus stays in the form. If that fails, load the page the ordinary way: it
// shows the results, the login page or the error.
(function () {
    var form = document.querySelector("form.list-filters");
    if (!form || !window.htmx) return;
    // Back loads the page again: app.js would not run on a copy htmx kept.
    window.htmx.config.historyCacheSize = 0;
    window.htmx.config.refreshOnHistoryMiss = true;
    var wasInside = false;  // focus was in the results that are being replaced

    function ours(event) {
        var request = event.detail.requestConfig;
        return request && request.elt === form;
    }
    ["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach(function (name) {
        form.addEventListener(name, function (event) {
            event.stopPropagation();  // or the page says something was not saved
            form.submit();
        });
    });
    // While a change to a row is being saved, its answer needs that row, and the
    // results would miss the change. So a filter waits, and one already on its
    // way is cancelled. It is sent once everything is saved.
    var saving = false;
    var waiting = false;
    form.addEventListener("htmx:confirm", function (event) {
        if (!saving) return;
        event.preventDefault();
        waiting = true;
    });
    document.addEventListener("crm:saving", function (event) {
        saving = event.detail;
        if (saving && form.classList.contains("htmx-request")) {
            waiting = true;
            window.htmx.trigger(form, "htmx:abort");
        } else if (!saving && waiting) {
            waiting = false;
            window.htmx.trigger(form, "change");
        }
    });
    // Cancelled for a save, or a newer choice replaced this one.
    form.addEventListener("htmx:sendAbort", function (event) { event.stopPropagation(); });
    document.addEventListener("htmx:beforeSwap", function (event) {
        if (!ours(event) || !event.detail.shouldSwap) return;
        if (event.detail.serverResponse.indexOf('id="results"') < 0) {  // the session has ended
            event.preventDefault();
            form.submit();
            return;
        }
        wasInside = document.getElementById("results").contains(document.activeElement);
    });
    document.addEventListener("htmx:afterSettle", function (event) {
        if (!ours(event) || !wasInside) return;
        wasInside = false;
        if (document.activeElement === document.body) document.getElementById("results").focus();
    });
})();
