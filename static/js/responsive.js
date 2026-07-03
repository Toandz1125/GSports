(function () {
    'use strict';

    window.GSportsResponsiveSidebar = true;

    document.addEventListener('DOMContentLoaded', function () {
        var sidebar = document.querySelector('[data-sidebar]') || document.getElementById('sidebar');
        var overlay = document.querySelector('[data-sidebar-overlay]') || document.getElementById('sidebar-backdrop');
        var toggles = document.querySelectorAll('[data-sidebar-toggle], #sidebar-toggle');
        var closeButtons = document.querySelectorAll('[data-sidebar-close], #sidebar-close-btn');
        var desktopQuery = window.matchMedia('(min-width: 1024px)');

        if (!sidebar || !toggles.length) return;

        function isDesktop() {
            return desktopQuery.matches;
        }

        function setExpanded(expanded) {
            toggles.forEach(function (button) {
                button.setAttribute('aria-expanded', expanded ? 'true' : 'false');
            });
        }

        function setOverlayVisible(visible) {
            if (!overlay) return;
            overlay.hidden = !visible;
            overlay.classList.toggle('sidebar-backdrop--show', visible);
            overlay.setAttribute('aria-hidden', visible ? 'false' : 'true');
        }

        function openSidebar() {
            if (isDesktop()) return;
            sidebar.classList.add('sidebar--open');
            document.body.classList.add('sidebar-open');
            setOverlayVisible(true);
            setExpanded(true);
        }

        function closeSidebar() {
            sidebar.classList.remove('sidebar--open');
            document.body.classList.remove('sidebar-open');
            setOverlayVisible(false);
            setExpanded(false);
        }

        toggles.forEach(function (button) {
            button.setAttribute('aria-controls', sidebar.id || 'sidebar');
            button.setAttribute('aria-expanded', 'false');
            button.addEventListener('click', function (event) {
                event.preventDefault();
                event.stopPropagation();
                if (sidebar.classList.contains('sidebar--open') || document.body.classList.contains('sidebar-open')) {
                    closeSidebar();
                } else {
                    openSidebar();
                }
            });
        });

        closeButtons.forEach(function (button) {
            button.addEventListener('click', function (event) {
                event.preventDefault();
                closeSidebar();
            });
        });

        if (overlay) {
            overlay.addEventListener('click', closeSidebar);
        }

        sidebar.addEventListener('click', function (event) {
            var link = event.target.closest('a');
            if (link && !isDesktop()) {
                closeSidebar();
            }
        });

        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && !isDesktop()) {
                closeSidebar();
            }
        });

        function handleViewportChange() {
            if (isDesktop()) {
                closeSidebar();
            }
        }

        if (typeof desktopQuery.addEventListener === 'function') {
            desktopQuery.addEventListener('change', handleViewportChange);
        } else if (typeof desktopQuery.addListener === 'function') {
            desktopQuery.addListener(handleViewportChange);
        }

        closeSidebar();
    });
})();
