<?php
/* Copyright (C) 2026 NLCNPM23CS-09 — Dolibarr AI Agent
 *
 * Admin configuration page for AI Agent Harness URL.
 */

// Load Dolibarr environment
$res = 0;
if (!$res && !empty($_SERVER['CONTEXT_DOCUMENT_ROOT'])) {
	$res = @include $_SERVER['CONTEXT_DOCUMENT_ROOT'].'/main.inc.php';
}
$tmp = empty($_SERVER['SCRIPT_FILENAME']) ? '' : $_SERVER['SCRIPT_FILENAME'];
$tmp2 = realpath(__FILE__);
$i = strlen($tmp) - 1;
$j = strlen($tmp2) - 1;
while ($i > 0 && $j > 0 && isset($tmp[$i]) && isset($tmp2[$j]) && $tmp[$i] == $tmp2[$j]) {
	$i--;
	$j--;
}
if (!$res && $i > 0 && file_exists(substr($tmp, 0, ($i + 1)).'/main.inc.php')) {
	$res = @include substr($tmp, 0, ($i + 1)).'/main.inc.php';
}
if (!$res && $i > 0 && file_exists(dirname(substr($tmp, 0, ($i + 1))).'/main.inc.php')) {
	$res = @include dirname(substr($tmp, 0, ($i + 1))).'/main.inc.php';
}
if (!$res && file_exists('../../../main.inc.php')) {
	$res = @include '../../../main.inc.php';
}
if (!$res && file_exists('../../main.inc.php')) {
	$res = @include '../../main.inc.php';
}
if (!$res) {
	die('Include of main fails');
}

require_once DOL_DOCUMENT_ROOT.'/core/lib/admin.lib.php';

$langs->loadLangs(array('admin', 'aiagent@aiagent'));

if (!$user->admin) {
	accessforbidden();
}

$action = GETPOST('action', 'aZ09');
$defaultHarnessUrl = 'http://127.0.0.1:8001';

if ($action === 'update') {
	$rawUrl = trim((string) GETPOST('AIAGENT_HARNESS_URL', 'alphanohtml'));
	$cleanUrl = rtrim($rawUrl, '/');
	$scheme = strtolower((string) parse_url($cleanUrl, PHP_URL_SCHEME));

	if (empty($cleanUrl) || !filter_var($cleanUrl, FILTER_VALIDATE_URL) || !in_array($scheme, array('http', 'https'), true)) {
		setEventMessages($langs->trans('AiAgentInvalidUrl'), null, 'errors');
	} else {
		$result = dolibarr_set_const($db, 'AIAGENT_HARNESS_URL', $cleanUrl, 'chaine', 0, '', $conf->entity);
		if ($result > 0) {
			setEventMessages($langs->trans('SetupSaved'), null, 'mesgs');
		} else {
			setEventMessages($langs->trans('Error'), null, 'errors');
		}
	}
}

$currentUrl = getDolGlobalString('AIAGENT_HARNESS_URL', $defaultHarnessUrl);

llxHeader('', $langs->trans('AiAgentSetupTitle'));

$linkback = '<a href="'.DOL_URL_ROOT.'/admin/modules.php?restore_lastsearch_values=1">'.$langs->trans('BackToModuleList').'</a>';
print load_fiche_titre($langs->trans('AiAgentSetupTitle'), $linkback, 'title_setup');

print '<p class="opacitymedium">'.$langs->trans('AiAgentSetupDesc').'</p>';

print '<form method="POST" action="'.$_SERVER['PHP_SELF'].'">';
print '<input type="hidden" name="token" value="'.newToken().'">';
print '<input type="hidden" name="action" value="update">';

print '<table class="noborder centpercent">';
print '<tr class="liste_titre">';
print '<td>'.$langs->trans('Parameter').'</td>';
print '<td>'.$langs->trans('Value').'</td>';
print '</tr>';

print '<tr class="oddeven">';
print '<td class="titlefield"><strong>'.$langs->trans('AiAgentHarnessUrlLabel').'</strong><br>';
print '<span class="opacitymedium">'.$langs->trans('AiAgentHarnessUrlHelp').'</span></td>';
print '<td><input type="url" class="minwidth400" name="AIAGENT_HARNESS_URL" value="'.dol_escape_htmltag($currentUrl).'" required></td>';
print '</tr>';
print '</table>';

print '<div class="center" style="margin-top: 16px;">';
print '<input type="submit" class="button button-save" value="'.$langs->trans('Save').'">';
print ' &nbsp; <a class="button" href="'.dol_buildpath('/aiagent/index.php', 1).'">'.$langs->trans('AiAgentOpenWorkspace').'</a>';
print '</div>';

print '</form>';

llxFooter();
$db->close();
