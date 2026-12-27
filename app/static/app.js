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
