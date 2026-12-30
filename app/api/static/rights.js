/* Droits d'un compte : un modèle coche les cases, sans accès elles disparaissent. */
(function () {
  "use strict";
  function each(root, selector, fn) {
    Array.prototype.forEach.call(root.querySelectorAll(selector), fn);
  }
  each(document, ".js-rights", function (root) {
    var owner = root.querySelector(".js-owner");
    function sync() {
      each(root, ".js-server", function (server) {
        server.hidden = server.disabled = !!(owner && owner.checked);
        var open = server.querySelector(".js-access").checked;
        server.querySelector(".perm-groups").hidden = !open;
        each(server, ".js-perms", function (group) { group.disabled = !open; });
      });
    }
    root.addEventListener("change", function (event) {
      var target = event.target;
      var server = target.closest(".js-server");
      if (server && target.classList.contains("js-model") && target.value) {
        var keys = target.selectedOptions[0].getAttribute("data-keys").split(" ");
        server.querySelector(".js-access").checked = true;
        each(server, "[data-key]", function (box) {
          box.checked = keys.indexOf(box.getAttribute("data-key")) !== -1;
        });
      } else if (server) {
        server.querySelector(".js-model").value = "";
      }
      sync();
    });
    sync();
  });
})();
