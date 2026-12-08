<?php
/* Copyright (C) 2026 NLCNPM23CS-09 — Dolibarr AI Agent
 *
 * Authenticated Dolibarr page embedding the AI Agent Harness interface.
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
if (!$res && file_exists('../../main.inc.php')) {
	$res = @include '../../main.inc.php';
}
if (!$res && file_exists('../main.inc.php')) {
	$res = @include '../main.inc.php';
}
if (!$res) {
	die('Include of main fails');
}

$langs->loadLangs(array('aiagent@aiagent'));

if (!$user->admin && !$user->hasRight('aiagent', 'chat', 'use')) {
	accessforbidden();
}

$harnessUrl = rtrim(getDolGlobalString('AIAGENT_HARNESS_URL', 'http://127.0.0.1:8001'), '/');
$userLogin = (string) ($user->login ?: 'dolibarr-user');
$iframeUrl = $harnessUrl.'/?user='.rawurlencode($userLogin).'&embed=1';

llxHeader('', $langs->trans('AiAgentPageTitle'));

print '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;">';
print '<div>';
print '<h2 style="margin:0;">'.$langs->trans('AiAgentPageTitle').'</h2>';
print '<span class="opacitymedium">'.$langs->trans('AiAgentLoggedInAs').': <strong>'.dol_escape_htmltag($userLogin).'</strong>';
print ' &nbsp;|&nbsp; Harness: <code>'.dol_escape_htmltag($harnessUrl).'</code></span>';
print '</div>';
print '<div>';
print '<a class="butAction" href="'.dol_escape_htmltag($iframeUrl).'" target="_blank" rel="noopener noreferrer">'.$langs->trans('AiAgentOpenNewTab').'</a>';
if ($user->admin) {
	print '<a class="butAction" href="'.dol_buildpath('/aiagent/admin/setup.php', 1).'">'.$langs->trans('AiAgentMenuSetup').'</a>';
}
print '</div>';
print '</div>';

print '<div style="border:1px solid #d5dbe5;border-radius:10px;overflow:hidden;background:#f4f6fb;box-shadow:0 2px 10px rgba(0,0,0,0.05);">';
print '<iframe ';
print 'src="'.dol_escape_htmltag($iframeUrl).'" ';
print 'title="'.dol_escape_htmltag($langs->trans('AiAgentPageTitle')).'" ';
print 'style="width:100%;height:78vh;min-height:680px;border:0;display:block;" ';
print 'loading="lazy"';
print '></iframe>';
print '</div>';

llxFooter();
$db->close();
