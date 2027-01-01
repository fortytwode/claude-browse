// Compact Agent Board project chooser. Tracker reads and writes belong to the host.
"use strict";
window.createTrackerUI = function ({ el, trackerProjects, trackerItems, trackerSpaces, saveTracker }) {
  function trackerPath(project) {
    return [project.space, project.folder, project.name].filter(Boolean).join(" › ");
  }
  function openTrackerChooser(task, info, location) {
    var dialog = el("dialog", "tracker-dialog"),
      heading = el("h2"), header = el("div", "tracker-header"),
      controls = el("fieldset"), notice = el("div", "tracker-notice"),
      projects = trackerProjects(), query = "", saving = false;
    function button(text, click, cls) {
      var node = el("button", cls, text);
      node.type = "button";
      node.addEventListener("click", click);
      return node;
    }
    var close = button("×", function () { dialog.close(); }, "tracker-close");
    close.setAttribute("aria-label", "Close project chooser");
    heading.id = "tracker-heading";
    dialog.setAttribute("aria-labelledby", heading.id);
    notice.setAttribute("role", "status");
    header.append(heading, close);
    dialog.append(header, el("p", "tracker-thread", task.title || "Untitled thread"),
      el("p", "tracker-location", location), controls, notice);
    dialog.addEventListener("cancel", function (event) { if (saving) event.preventDefault(); });
    dialog.addEventListener("close", function () { dialog.remove(); });
    document.body.appendChild(dialog);

    function page(title, back) {
      heading.textContent = title;
      notice.textContent = "";
      controls.replaceChildren();
      if (back) controls.appendChild(button("‹ Projects", choose, "tracker-back"));
      dialog.scrollTop = 0;
    }
    async function save(payload) {
      if (saving) return;
      saving = controls.disabled = close.disabled = true;
      notice.textContent = "Saving…";
      try {
        await saveTracker(task, payload);
        dialog.close();
      } catch (error) {
        notice.textContent = error.message || "Could not save the project.";
      } finally {
        saving = controls.disabled = close.disabled = false;
      }
    }
    function field(label, tag) {
      var wrapper = el("label", "", label), input = el(tag);
      wrapper.appendChild(input);
      controls.appendChild(wrapper);
      return input;
    }
    function option(select, name, value) {
      var node = el("option", "", name);
      node.value = value;
      select.appendChild(node);
    }
    function create(project) {
      page(project ? "New work item" : "New project", true);
      var name, space, folder, spaces = trackerSpaces();
      if (project) controls.appendChild(el("p", "", trackerPath(project)));
      else {
        name = field("Project name", "input");
        name.maxLength = 120;
        name.value = query.trim();
        space = field("Space", "select");
        if (spaces.length !== 1) option(space, "Choose a space", "");
        spaces.forEach(function (item) { option(space, item.name, item.id); });
        folder = field("Folder (optional)", "select");
        function updateFolders() {
          var selected = spaces.find(function (item) { return item.id === space.value; });
          folder.replaceChildren();
          option(folder, "No folder", "");
          if (selected) selected.folders.forEach(function (item) { option(folder, item.name, item.id); });
          folder.disabled = !selected || !selected.folders.length;
        }
        space.addEventListener("change", updateFolders);
        updateFolders();
      }
      var title = field("Work item title", "input");
      title.maxLength = 240;
      title.value = task.title || "";
      controls.append(el("p", "tracker-hint", "This title will be visible in Project Tracker. The conversation link stays private."),
        button(project ? "Create and link work item" : "Create project and link work item", function () {
          if (!project && !name.value.trim()) { notice.textContent = "Enter a project name."; return name.focus(); }
          if (!project && name.value.trim().length > 120) { notice.textContent = "Use at most 120 characters for the project name."; return name.focus(); }
          if (!project && !space.value) { notice.textContent = "Choose a space."; return space.focus(); }
          if (!title.value.trim()) { notice.textContent = "Enter a work item title."; return title.focus(); }
          if (title.value.trim().length > 240) { notice.textContent = "Use at most 240 characters for the work item title."; return title.focus(); }
          save(project ? { action: "create_item", project_id: project.id, title: title.value.trim() }
            : { action: "create_project", name: name.value.trim(), title: title.value.trim(),
              space_id: space.value, folder_id: folder.value || null });
        }, "tracker-confirm"));
      (name || title).focus();
    }
    async function chooseItem(project) {
      page("Link a work item", true);
      var list = el("div", "tracker-list");
      controls.append(el("p", "", trackerPath(project)), list);
      list.textContent = "Loading work items…";
      controls.children[0].focus();
      try {
        var items = await trackerItems(project.id, info.scope_id);
        if (!dialog.open || list.parentElement !== controls) return;
        list.textContent = items.length ? "" : "No work items in this project.";
        items.forEach(function (item) {
          list.appendChild(button(item.title, function () {
            save({ action: "link", project_id: project.id, item_id: item.id });
          }, "tracker-item"));
        });
        controls.appendChild(button("+ New work item…", function () { create(project); }, "tracker-new"));
      } catch (error) {
        list.textContent = error.message || "Could not load work items.";
      }
    }
    function choose() {
      page("Choose project");
      var search = el("input"), list = el("div", "tracker-list");
      search.type = "search";
      search.value = query;
      search.placeholder = "Search projects";
      search.setAttribute("aria-label", search.placeholder);
      controls.append(search, list);
      if (info.incomplete) notice.textContent = "Some linked work is archived or unavailable.";
      if (trackerSpaces().length)
        controls.appendChild(button("+ Create project…", function () { create(null); }, "tracker-new"));
      function filter() {
        query = search.value;
        var needle = query.trim().toLowerCase(), matches = new Map();
        projects.forEach(function (project) {
          if (trackerPath(project).toLowerCase().includes(needle)) matches.set(project.id, project);
        });
        list.replaceChildren();
        function group(label, ids) {
          var headingShown = false;
          ids.forEach(function (id) {
            var project = matches.get(id), current = id === info.current;
            if (!project) return;
            matches.delete(id);
            if (!headingShown) list.appendChild(el("h3", "", label));
            headingShown = true;
            var pick = button(project.name, function () {
              if (current) return dialog.close();
              if (info.linked.includes(id)) return save({ action: "select", project_id: id });
              chooseItem(project);
            }, "tracker-project");
            if (current) pick.setAttribute("aria-current", "true");
            pick.appendChild(el("small", "", [project.space, project.folder].filter(Boolean).join(" › ")));
            list.appendChild(pick);
          });
        }
        group("Current project", [info.current]);
        group("Linked to this thread", info.linked);
        group("Suggested for this repo", info.suggested);
        group("Other projects", Array.from(matches.keys()));
        if (!list.children.length) list.textContent = "No matching projects.";
        list.scrollTop = 0;
      }
      search.addEventListener("input", filter);
      filter();
      search.focus();
    }
    dialog.showModal();
    choose();
  }
  function renderTrackerLine(task, info, repo, folder) {
    var projects = trackerProjects(),
      project = projects.find(function (entry) { return entry.id === info.current; }),
      line = el("div", "desktop-tracker"),
      label = info.linked.length || info.incomplete ? "Choose project" : "Link project",
      location = [info.repo || repo.textContent, folder.title || repo.title].filter(Boolean).join(" · ");
    if (project) {
      var duplicate = projects.some(function (entry) { return entry.id !== project.id && entry.name === project.name; });
      label = duplicate ? trackerPath(project) : project.name;
    } else line.appendChild(folder.textContent ? folder : repo);
    var pick = el("button", "desktop-project-picker");
    pick.type = "button";
    pick.classList.toggle("is-linked", Boolean(project));
    pick.appendChild(el("span", "", label));
    pick.setAttribute("aria-label", label + " for " + (task.title || "thread"));
    pick.setAttribute("aria-haspopup", "dialog");
    pick.disabled = !info.available;
    pick.title = [project && trackerPath(project), location, info.reason].filter(Boolean).join("\n");
    pick.addEventListener("click", function () { openTrackerChooser(task, info, location); });
    line.appendChild(pick);
    return line;
  }
  return { renderTrackerLine };
};
