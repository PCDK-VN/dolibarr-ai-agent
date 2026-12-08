<?php
/* Copyright (C) 2026 NLCNPM23CS-09 — Dolibarr AI Agent
 *
 * Module descriptor for Dolibarr AI Agent Extension (Dolibarr 19.0.2).
 */

include_once DOL_DOCUMENT_ROOT.'/core/modules/DolibarrModules.class.php';

/**
 * Description and activation class for module AiAgent
 */
class modAiAgent extends DolibarrModules
{
	/**
	 * Constructor. Define names, constants, directories, boxes, permissions, menus.
	 *
	 * @param DoliDB $db Database handler
	 */
	public function __construct($db)
	{
		global $langs, $conf;

		$this->db = $db;

		// Unique module ID in custom range (> 500000)
		$this->numero = 500100;
		$this->rights_class = 'aiagent';
		$this->family = 'other';
		$this->module_position = '90';
		$this->name = preg_replace('/^mod/i', '', get_class($this));
		$this->description = 'Dolibarr AI Agent (Harness - Loop - Graph) Integration';
		$this->descriptionlong = 'Tích hợp trợ lý AI (FastAPI Harness, ReAct Loop, LangGraph HITL) trực tiếp vào giao diện Dolibarr ERP/CRM.';
		$this->editor_name = 'NLCNPM23CS-09';
		$this->editor_url = '';
		$this->version = '1.0.0';
		$this->const_name = 'MAIN_MODULE_'.strtoupper($this->name);
		$this->picto = 'fa-robot';

		$this->module_parts = array(
			'triggers' => 0,
			'login' => 0,
			'substitutions' => 0,
			'menus' => 0,
			'tpl' => 0,
			'barcode' => 0,
			'models' => 0,
			'printing' => 0,
			'theme' => 0,
			'css' => array(),
			'js' => array(),
			'hooks' => array(),
			'moduleforexternal' => 0,
		);

		$this->dirs = array('/aiagent/temp');
		$this->config_page_url = array('setup.php@aiagent');
		$this->hidden = false;
		$this->depends = array('modApi');
		$this->requiredby = array();
		$this->conflictwith = array();
		$this->langfiles = array('aiagent@aiagent');
		$this->phpmin = array(7, 4);
		$this->need_dolibarr_version = array(18, 0);
		$this->warnings_activation = array();
		$this->warnings_activation_ext = array();

		// Default module constants
		$this->const = array(
			0 => array(
				'AIAGENT_HARNESS_URL',
				'chaine',
				'http://127.0.0.1:8001',
				'URL của dịch vụ FastAPI AI Agent Harness',
				0,
				'current',
				1,
			),
		);

		if (!isModEnabled('aiagent')) {
			$conf->aiagent = new stdClass();
			$conf->aiagent->enabled = 0;
		}

		$this->tabs = array();
		$this->dictionaries = array();
		$this->boxes = array();
		$this->cronjobs = array();

		// Permissions
		$this->rights = array();
		$r = 0;

		$this->rights[$r][0] = $this->numero + 1;
		$this->rights[$r][1] = 'Use AI Agent assistant and HITL workflows';
		$this->rights[$r][3] = 1;
		$this->rights[$r][4] = 'chat';
		$this->rights[$r][5] = 'use';
		$r++;

		$this->rights[$r][0] = $this->numero + 2;
		$this->rights[$r][1] = 'Configure AI Agent Harness connection';
		$this->rights[$r][3] = 0;
		$this->rights[$r][4] = 'config';
		$this->rights[$r][5] = 'write';
		$r++;

		// Menu entries
		$this->menu = array();
		$m = 0;

		$this->menu[$m++] = array(
			'fk_menu' => '',
			'type' => 'top',
			'titre' => 'AiAgentMenuTitle',
			'prefix' => img_picto('', $this->picto, 'class="pictofixedwidth valignmiddle"'),
			'mainmenu' => 'aiagent',
			'leftmenu' => '',
			'url' => '/aiagent/index.php',
			'langs' => 'aiagent@aiagent',
			'position' => 1001,
			'enabled' => 'isModEnabled("aiagent")',
			'perms' => '$user->hasRight("aiagent", "chat", "use")',
			'target' => '',
			'user' => 0,
		);

		$this->menu[$m++] = array(
			'fk_menu' => 'fk_mainmenu=aiagent',
			'type' => 'left',
			'titre' => 'AiAgentMenuWorkspace',
			'prefix' => img_picto('', $this->picto, 'class="pictofixedwidth valignmiddle"'),
			'mainmenu' => 'aiagent',
			'leftmenu' => 'aiagent_workspace',
			'url' => '/aiagent/index.php',
			'langs' => 'aiagent@aiagent',
			'position' => 1002,
			'enabled' => 'isModEnabled("aiagent")',
			'perms' => '$user->hasRight("aiagent", "chat", "use")',
			'target' => '',
			'user' => 0,
		);

		$this->menu[$m++] = array(
			'fk_menu' => 'fk_mainmenu=aiagent',
			'type' => 'left',
			'titre' => 'AiAgentMenuSetup',
			'mainmenu' => 'aiagent',
			'leftmenu' => 'aiagent_setup',
			'url' => '/aiagent/admin/setup.php',
			'langs' => 'aiagent@aiagent',
			'position' => 1003,
			'enabled' => 'isModEnabled("aiagent")',
			'perms' => '$user->admin',
			'target' => '',
			'user' => 0,
		);
	}

	/**
	 * Function called when module is enabled.
	 *
	 * @param string $options Options when enabling module
	 * @return int 1 if OK, 0 if KO
	 */
	public function init($options = '')
	{
		$sql = array();
		return $this->_init($sql, $options);
	}

	/**
	 * Function called when module is disabled.
	 *
	 * @param string $options Options when disabling module
	 * @return int 1 if OK, 0 if KO
	 */
	public function remove($options = '')
	{
		$sql = array();
		return $this->_remove($sql, $options);
	}
}
