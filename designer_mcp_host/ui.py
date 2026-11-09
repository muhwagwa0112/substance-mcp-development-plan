from pathlib import Path
import subprocess

from substance_mcp_common.errors import PreconditionError, HostError
from .base import handle, same
from .codec import sdk


class UI:
    def ui(self):
        manager = self.app.getUIMgr()
        if manager is None:
            raise PreconditionError("ui_unavailable", "No Designer UI manager is active.")
        return manager

    def record_event(self, name, values):
        self._sequence += 1
        native_values = [v.decode("utf-8", errors="replace") if isinstance(v, bytes) else v for v in values]
        self._events.append({"sequence": self._sequence, "event": name, "args": native_values})
        if name in ("after_file_closed", "after_file_loaded") and len(values) > 1 and values[1] is True:
            # Close/reopen may reuse an allocation; rotate identity even when
            # it happens wholly between two bridge requests.
            self._package_lifetimes.clear()
        if self.ctx is not None:
            self.ctx.bump()
            self.ctx._fingerprint = None

    def register_callbacks(self):
        for name, method in (("before_file_loaded", self.app.registerBeforeFileLoadedCallback),
                ("after_file_loaded", self.app.registerAfterFileLoadedCallback),
                ("before_file_saved", self.app.registerBeforeFileSavedCallback),
                ("after_file_saved", self.app.registerAfterFileSavedCallback),
                ("before_file_closed", self.app.registerBeforeFileClosedCallback),
                ("after_file_closed", self.app.registerAfterFileClosedCallback)):
            callback = lambda *args, event=name: self.record_event(event, args)
            self._callbacks.append((self.app, method(callback)))
        manager = self.app.getUIMgr()
        if manager is not None:
            for name, method in (("graph_view_created", manager.registerGraphViewCreatedCallback),
                    ("explorer_created", manager.registerExplorerCreatedCallback),
                    ("explorer_selection_changed", manager.registerExplorerSelectionChangedCallback)):
                callback = lambda *args, event=name: self.record_event(event, args)
                self._callbacks.append((manager, method(callback)))

    def op_ui_state(self, args):
        manager = self.ui()
        graph = manager.getCurrentGraph()
        if graph is not None:
            self.nodes_native(graph)
        views = []
        for index in range(manager.getGraphViewIDCount()):
            view = manager.getGraphViewIDAt(index)
            g = manager.getGraphFromGraphViewID(view)
            views.append({"id": view, "graph": self.ref(g, "graph") if g is not None else None})
        return {"graph": self.ref(graph, "graph") if graph is not None else None,
                "selected_nodes": [self.node_info(n, graph) for n in manager.getCurrentGraphSelectedNodes() or []] if graph else [],
                "selected_objects": [self.object_info(o, graph) for o in manager.getCurrentGraphSelectedObjects() or []] if graph else [],
                "views": views, "viewer_camera_environment": "not_exposed_by_SDUIMgr"}

    def op_ui_open(self, args):
        resource = self.resolve(args["resource"])
        if not isinstance(resource, sdk("sdresource", "SDResource")):
            raise PreconditionError("resource_required", "Open an explicit resource or graph.")
        manager = self.ui()
        manager.openResourceInEditor(resource)
        if args.get("select"):
            manager.setExplorerSelection(resource)
        return {"open_dispatched": True, "resource": self.resource_info(resource)}

    def op_ui_focus(self, args):
        manager = self.ui()
        graph = self.graph(args["graph"])
        node = self.node(args["node"], graph)
        views = [manager.getGraphViewIDAt(i) for i in range(manager.getGraphViewIDCount())]
        matching = [view for view in views if same(manager.getGraphFromGraphViewID(view), graph)]
        if "view_id" in args:
            if args["view_id"] not in matching:
                raise PreconditionError("wrong_graph_view", "View does not display the referenced graph.")
            view = args["view_id"]
        elif len(matching) == 1:
            view = matching[0]
        else:
            raise PreconditionError("view_required", "Open the graph or specify one of its exact view IDs.", {"matching_views": matching})
        manager.focusGraphNode(view, node)
        return {"focused": self.ref(node, "node"), "view_id": view, "bbox": self.codec.encode(manager.getGraphNodeBBox(view, node))}

    def op_ui_events(self, args):
        return {"sequence": self._sequence, "events": [e for e in self._events if e["sequence"] > args.get("after", 0)],
                "truncated": bool(self._events and args.get("after", 0) < self._events[0]["sequence"] - 1)}

    def qt_window(self):
        import shiboken6
        from .qt_lifetime import retain_window
        retained = getattr(self, "_qt_main_window", None)
        if retained is not None and shiboken6.isValid(retained):
            return retained
        wrapper = self.app.getQtForPythonUIMgr()
        window = wrapper.getMainWindow() if wrapper is not None else None
        if window is None:
            raise PreconditionError("qt_window_unavailable", "Designer has no Qt main window.")
        # Keep the SDK's borrowed root wrapper alive. Collecting a temporary
        # root invalidates its Python child wrappers even while C++ widgets
        # continue to exist, making subsequent typed discovery appear empty.
        self._qt_main_window = retain_window(window)
        parents, parent = [], window.parentWidget()
        while parent is not None:
            parents.append(parent)
            parent = parent.parentWidget()
        self._qt_main_window_parents = parents
        return window

    def op_ui_dock_create(self, args):
        import json
        from PySide6.QtWidgets import QDockWidget, QPlainTextEdit
        identifier = args["identifier"]
        if not identifier or identifier in self._docks:
            raise PreconditionError("dock_identifier", "Use a nonempty identifier not already created in this adapter.")
        obj = self.resolve(args["target"])
        if isinstance(obj, sdk("sdpackage", "SDPackage")):
            data = self.package_info(obj, True)
        elif isinstance(obj, sdk("sdgraph", "SDGraph")):
            data = self.graph_info(obj)
        elif isinstance(obj, sdk("sdnode", "SDNode")):
            data = self.node_info(obj, self.node_graphs[handle(obj)], True)
        elif isinstance(obj, sdk("sdresource", "SDResource")):
            data = self.resource_info(obj, True)
        else:
            raise PreconditionError("inspector_target", "Inspector supports package, resource, graph or node references.")
        # Serialize before creating any UI so unsupported native data cannot
        # leave a partially constructed dock behind.
        text = json.dumps(self.ctx.encode(data), ensure_ascii=False, indent=2, allow_nan=False)
        wrapper = self.app.getQtForPythonUIMgr()
        if wrapper is None:
            raise PreconditionError("ui_unavailable", "Qt UI wrapper is unavailable.")
        dock = wrapper.newDockWidget(identifier, args["title"])
        if not isinstance(dock, QDockWidget):
            raise HostError("unexpected_dock_widget", "Native factory did not return a QDockWidget.")
        content = QPlainTextEdit(dock)
        content.setReadOnly(True)
        content.setPlainText(text)
        dock.setWidget(content)
        dock.show()
        self._docks[identifier] = dock
        return {"dock": self.ref(dock, "qt_dock"), "identifier": identifier, "content_revision": self.ctx.revision}

    def op_ui_dock_close(self, args):
        dock = self.resolve(args["dock"], "qt_dock")
        identifiers = [key for key, value in self._docks.items() if value is dock]
        if not identifiers:
            raise PreconditionError("dock_not_owned", "Dock was not created by this adapter.")
        dock.close()
        dock.deleteLater()
        for key in identifiers:
            del self._docks[key]
        self.ctx.refs.remove(args["dock"])
        return {"closed": identifiers}

    def op_ui_actions(self, args):
        import shiboken6
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import QApplication, QWidget, QLabel, QAbstractButton, QStackedWidget, QMenu
        window = self.qt_window()
        query = args.get("query", "").casefold()
        actions = []
        for action in window.findChildren(QAction):
            if not shiboken6.isValid(action):
                continue
            name, text = action.objectName(), action.text()
            if query and query not in (name + " " + text).casefold():
                continue
            actions.append({"ref": self.ref(action, "qt_action"), "object_name": name, "text": text,
                            "enabled": action.isEnabled(), "visible": action.isVisible(), "checkable": action.isCheckable(),
                            "checked": action.isChecked(), "shortcut": action.shortcut().toString()})
        widgets = [{"object_name": widget.objectName(), "class": widget.metaObject().className(),
                    "visible": widget.isVisible(), "width": widget.width(), "height": widget.height()}
                   for widget in [window] + window.findChildren(QWidget)
                   if shiboken6.isValid(widget) and widget.objectName() and (not query or query in widget.objectName().casefold())]
        roots = [{"object_name": root.objectName(), "class": root.metaObject().className(),
                  "title": root.windowTitle(), "visible": root.isVisible(), "minimized": root.isMinimized(),
                  "size": [root.width(), root.height()], "sdk_main_window": root is window}
                 for root in QApplication.topLevelWidgets() if shiboken6.isValid(root)]
        labels = [{"object_name": label.objectName(), "text": label.text(),
                   "parent_name": label.parentWidget().objectName() if label.parentWidget() else None,
                   "parent_valid": shiboken6.isValid(label.parentWidget()) if label.parentWidget() else False,
                   "panel_class": label.parentWidget().parentWidget().metaObject().className() if label.parentWidget() and label.parentWidget().parentWidget() else None,
                   "visible": label.isVisible()}
                  for label in window.findChildren(QLabel)
                  if shiboken6.isValid(label) and label.objectName() == "title-label"]
        workspace = []
        for root in QApplication.topLevelWidgets():
            if not shiboken6.isValid(root) or not isinstance(root, QStackedWidget) or root.windowTitle() != "Adobe Substance 3D Designer":
                continue
            page = root.currentWidget()
            workspace.append({"index": root.currentIndex(), "count": root.count(),
                              "page_class": page.metaObject().className() if page else None,
                              "buttons": []})
            if page is not None and page.metaObject().className() == "Alg::HomeScreen::HomeScreen":
                workspace[-1]["buttons"] = [{"name": b.objectName(), "class": b.metaObject().className(),
                                             "text": b.text(), "tooltip": b.toolTip(),
                                             "visible": b.isVisible(), "enabled": b.isEnabled()}
                                            for b in page.findChildren(QAbstractButton) if shiboken6.isValid(b)]
        menus = [{"object_name": menu.objectName(), "title": menu.title(),
                  "path": self.widget_path(menu),
                  "actions": [{"text": action.text(), "submenu": action.menu() is not None,
                               "enabled": action.isEnabled()} for action in menu.actions()]}
                 for menu in window.findChildren(QMenu)
                 if shiboken6.isValid(menu) and (not query or query in menu.objectName().casefold() or query in menu.title().casefold())]
        return {"actions": actions, "widgets": widgets, "profile": {"host": self.app.getVersion()},
                "top_level_windows": roots, "panel_titles": labels, "workspace": workspace, "menus": menus,
                "scope": "observed Qt controls; no inferred semantic viewer API"}

    def op_ui_action_trigger(self, args):
        action = self.resolve(args["action"], "qt_action")
        if not action.isEnabled() or not action.isVisible():
            raise PreconditionError("action_unavailable", "The discovered Qt action is disabled or hidden.")
        name, text = action.objectName(), action.text()
        action.trigger()
        return {"dispatched": True, "object_name": name, "text": text, "result_verified": False}

    def op_ui_workspace_enter(self, args):
        """Use Designer's observed HomeScreen close button, without activating it."""
        import shiboken6
        from PySide6.QtWidgets import QApplication, QAbstractButton, QStackedWidget
        roots = [root for root in QApplication.topLevelWidgets()
                 if shiboken6.isValid(root) and isinstance(root, QStackedWidget)
                 and root.windowTitle() == "Adobe Substance 3D Designer"]
        if len(roots) != 1:
            raise PreconditionError("workspace_not_unique", "Designer workspace stack is not uniquely observable.")
        root = roots[0]
        page = root.currentWidget()
        if page is not None and page.metaObject().className() != "Alg::HomeScreen::HomeScreen":
            return {"home_closed": True, "changed": False, "page_class": page.metaObject().className()}
        buttons = [b for b in page.findChildren(QAbstractButton)
                   if shiboken6.isValid(b) and b.objectName() == "close_btn"
                   and b.metaObject().className() == "Alg::HomeScreen::SpectrumButton" and b.isVisible() and b.isEnabled()] if page else []
        if len(buttons) != 1:
            raise PreconditionError("home_close_unavailable", "This native home screen does not expose its observed close control.")
        before = root.currentIndex()
        buttons[0].click()
        current = root.currentWidget()
        closed = current is not None and current.metaObject().className() != "Alg::HomeScreen::HomeScreen"
        if not closed:
            raise HostError("home_close_failed", "Native home close did not switch to the editor workspace.")
        return {"home_closed": True, "changed": before != root.currentIndex(),
                "page_class": current.metaObject().className(), "foreground_activation_requested": False}

    def op_ui_snapshot(self, args):
        from PySide6.QtWidgets import QWidget
        window = self.qt_window()
        name = args["widget"]
        matching = [widget for widget in [window] + window.findChildren(QWidget) if widget.objectName() == name]
        if not name or len(matching) != 1 or not matching[0].isVisible():
            raise PreconditionError("widget_not_unique_visible", "Use a unique visible object_name from ui_actions.")
        if ("node" in args) != ("output" in args):
            raise PreconditionError("node_output_required", "Supply node and output together for a native texture comparison handle.")
        texture = self.output_texture(self.node(args["node"]), args["output"]) if "node" in args else None
        path = self.file_path(args["path"], suffix=".png", overwrite=args.get("overwrite", False))
        pixmap = matching[0].grab()
        if pixmap.isNull() or not pixmap.save(path, "PNG"):
            raise HostError("widget_capture_failed", "Qt could not save the requested visible widget.")
        return {"path": path, "widget": name, "width": pixmap.width(), "height": pixmap.height(),
                "node_output": self.texture_info(texture) if texture is not None else None,
                "camera_environment_preserved_by_adapter": "capture_only; adapter did not modify controls",
                "sdf_visual_result_verified": False}

    def cli_paths(self):
        if hasattr(self, "_cli_paths"):
            return self._cli_paths
        root = Path(self.app.getPath(sdk("sdapplication", "SDApplicationPath").InstallationDir))
        result = {}
        for name in ("sbscooker", "sbsrender", "sbsupdater", "substance3d_baker"):
            candidates = [root / (name + ".exe"), root / "plugins" / "substance" / (name + ".exe")]
            if not any(p.is_file() for p in candidates):
                candidates.extend(root.rglob(name + ".exe"))
            found = next((p for p in candidates if p.is_file()), None)
            result[name] = str(found) if found is not None else None
        self._cli_paths = result
        return result

    def cli_capabilities(self):
        return {"binaries": {name: {"path": path, "present": path is not None,
                    "probe": self._cli.get(name), "execution_state": "typed_cancellable_QProcess_jobs",
                    "operations": {"sbscooker": ["cli_cook"], "sbsrender": ["cli_render", "cli_info"],
                        "sbsupdater": ["cli_update"], "substance3d_baker": ["cli_bake", "cli_info", "cli_baker_plan_update", "cli_baker_run"]}[name]}
                    for name, path in self.cli_paths().items()},
                "native_graph_independent": True, "sat_license_verified": False,
                "job_lifetime": "current_bridge_document_epoch; changing_user_packages_invalidates_owned_subprocesses"}

    def op_cli_capabilities(self, args):
        return self.cli_capabilities()

    def op_cli_probe(self, args):
        name = args["binary"]
        path = self.cli_paths().get(name)
        if path is None:
            raise PreconditionError("cli_unavailable", "This Designer installation does not contain the requested binary.")
        if name in self._cli:
            return self._cli[name]
        completed = subprocess.run([path, "--help"], shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=15,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        result = {"argv": [path, "--help"], "exit_code": completed.returncode,
                  "stdout": completed.stdout[:131072], "stderr": completed.stderr[:32768],
                  "help_available": completed.returncode == 0, "license_or_render_verified": False}
        self._cli[name] = result
        return result
