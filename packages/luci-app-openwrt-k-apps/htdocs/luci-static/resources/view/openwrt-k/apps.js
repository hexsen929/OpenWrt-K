'use strict';
'require view';
'require ui';

// Use the authenticated menu so installed apps and session permissions remain authoritative.
function applications(tree) {
	var admin = tree && tree.children && tree.children.admin;
	var result = [];
	if (!admin)
		return result;

	ui.menu.getChildren(admin).forEach(function(category) {
		var parent = admin.children[category.name] || category;
		var common = /^(services|vpn|nas|docker|statistics)$/.test(category.name);
		ui.menu.getChildren(parent).forEach(function(child) {
			var node = (parent.children && parent.children[child.name]) || child;
			var path = 'admin/' + category.name + '/' + child.name;
			var action = node.action || {};
			var nativePage = /^(status|system|admin_status)\//.test(action.path || '') ||
				(action.type === 'alias' && /^admin\/(status|system)\//.test(action.path || ''));
			var extra = /^(system|status)$/.test(category.name) && !nativePage;
			if ((!common && !extra) || node.satisfied === false || !node.title ||
				(action.type === 'view' && /^7dollar\//.test(action.path || '')))
				return;
			result.push({ path: path, title: _(node.title), category: _(category.title || category.name) });
		});
	});
	return result;
}

return view.extend({
	load: function() {
		return ui.menu.load();
	},

	render: function(tree) {
		var apps = applications(tree);
		var sections = [];
		var groups = {};
		apps.forEach(function(app) {
			if (!groups[app.category]) {
				groups[app.category] = [];
				sections.push(app.category);
			}
			groups[app.category].push(E('a', {
				'class': 'cbi-button cbi-button-neutral',
				'href': L.url.apply(L, app.path.split('/')),
				'style': 'display:inline-block;margin:0 0.65em 0.65em 0'
			}, [ app.title ]));
		});
		var content = [ E('h2', {}, [ _('应用') ]),
			E('p', {}, [ _('查看已安装应用的管理入口。') ]) ];
		sections.forEach(function(category) {
			content.push(E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, [ category ]),
				E('div', {}, groups[category])
			]));
		});
		if (!apps.length)
			content.push(E('p', {}, [ _('暂无可用应用。') ]));
		var system = adminSystem(tree);
		if (system)
			content.push(E('p', {}, [ E('a', { 'href': L.url('admin', 'system', system) }, [ _('管理软件包') ]) ]));
		return E('div', { 'class': 'cbi-map' }, content);
	},

	handleSave: null,
	handleSaveApply: null,
	handleReset: null
});

function adminSystem(tree) {
	var system = tree && tree.children && tree.children.admin &&
		tree.children.admin.children && tree.children.admin.children.system;
	return system && system.children && ['package-manager', 'opkg'].find(function(name) {
		return system.children[name] && system.children[name].satisfied !== false;
	});
}
