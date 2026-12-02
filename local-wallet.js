(() => {
  'use strict';

  const networks = {
    196: {name: 'X Layer', symbol: 'OKB', rpc: 'https://rpc.xlayer.tech'},
    56: {name: 'BNB Chain', symbol: 'BNB', rpc: 'https://bsc-dataseed.bnbchain.org'},
  };
  const addressPattern = /^0x[0-9a-f]{40}$/i;
  const storageKey = userId => 'tapecircle.device-wallet.v1.' + userId;
  const owner = () => {
    const session = window.TapeCircle?.state?.data;
    return session?.user?.id && session.csrf ? {id: session.user.id, csrf: session.csrf} : null;
  };
  const active = account => {
    const current = owner();
    return current?.id === account.id && current.csrf === account.csrf;
  };
  const walletLibrary = () => import('/vendor/ethers/ethers.min.js');
  const rejected = () => Object.assign(new Error('已取消钱包请求'), {code: 4001});
  let cancelPrompt;

  function storedWallet(account = owner()) {
    if (!account) return null;
    const raw = localStorage.getItem(storageKey(account.id));
    if (!raw) return null;
    const record = JSON.parse(raw);
    if (!addressPattern.test(record.address) || typeof record.keystore !== 'string')
      throw new Error('无法读取此设备的钱包文件');
    return {address: record.address.toLowerCase(), keystore: record.keystore};
  }

  function requestPassword(account, {title, detail = [], create = false}, perform) {
    if (!active(account) || cancelPrompt) throw new Error('请先完成当前的钱包操作');
    return new Promise((resolve, reject) => {
      const previous = document.activeElement;
      const dialog = document.createElement('dialog');
      dialog.className = 'tw-device-wallet';
      dialog.setAttribute('aria-labelledby', 'tw-device-title');
      dialog.style.cssText = 'width:min(30rem,calc(100vw - 2rem));max-height:85vh;padding:1.5rem;border-radius:16px;border:1px solid #8084aa;background:Canvas;color:CanvasText;z-index:4100';
      dialog.innerHTML = `<h2 id="tw-device-title"></h2><dl></dl>
        <form method="dialog">
          <label class="field">钱包密码<input class="input" name="password" type="password" required maxlength="256"></label>
          ${create ? '<label class="field">再次输入密码<input class="input" name="repeat" type="password" required maxlength="256" autocomplete="new-password"></label>' : ''}
          <p role="alert" hidden></p>
          <div class="modal-actions"><button type="button" class="secondary" data-cancel>取消</button><button type="submit" class="primary">${create ? '创建钱包' : '确认签名'}</button></div>
        </form>`;
      dialog.querySelector('h2').textContent = title;
      for (const [label, value] of detail) {
        const key = document.createElement('dt');
        const text = document.createElement('dd');
        key.textContent = label;
        text.textContent = value;
        text.style.cssText = 'margin:0 0 .55rem;white-space:pre-wrap;overflow-wrap:anywhere';
        dialog.querySelector('dl').append(key, text);
      }
      const form = dialog.querySelector('form');
      const passwordInput = form.elements.password;
      const feedback = form.querySelector('[role="alert"]');
      const submit = form.querySelector('[type="submit"]');
      passwordInput.autocomplete = create ? 'new-password' : 'current-password';
      let done = false;
      const finish = (error, value) => {
        if (done) return;
        done = true;
        form.reset();
        dialog.close();
        dialog.remove();
        cancelPrompt = null;
        if (previous?.isConnected) previous.focus();
        if (error) reject(error);
        else resolve(value);
      };
      const cancelled = () => finish(rejected());
      const continuing = () => {
        if (done || !active(account)) throw rejected();
      };
      cancelPrompt = cancelled;
      dialog.addEventListener('cancel', event => {
        event.preventDefault();
        cancelled();
      });
      form.querySelector('[data-cancel]').addEventListener('click', cancelled);
      form.addEventListener('submit', async event => {
        event.preventDefault();
        if (submit.disabled || done) return;
        const password = passwordInput.value;
        if (create && (password.trim().length < 12 || form.elements.repeat.value !== password)) {
          feedback.textContent = '请输入至少 12 个字符，并确认两次密码一致。';
          feedback.hidden = false;
          return;
        }
        feedback.hidden = true;
        submit.disabled = true;
        form.reset();
        try {
          continuing();
          finish(null, await perform(password, continuing));
        } catch (error) {
          if (done) return;
          if (error.code === 4001) {
            finish(error);
            return;
          }
          feedback.textContent = error.message || '钱包操作未完成';
          feedback.hidden = false;
          submit.disabled = false;
          passwordInput.focus();
        }
      });
      document.body.append(dialog);
      dialog.showModal();
      passwordInput.focus();
    });
  }

  async function createWallet() {
    const account = owner();
    if (!account || !window.isSecureContext || !navigator.locks?.request)
      throw new Error('请登录并在 HTTPS 或本地地址打开钱包');
    if (storedWallet(account)) return storedWallet(account).address;
    return requestPassword(account, {title: '创建 TapeCircle 钱包', create: true},
      (password, check) => navigator.locks.request(storageKey(account.id), async () => {
        check();
        const existing = storedWallet(account);
        if (existing) return existing.address;
        const {Wallet} = await walletLibrary();
        const wallet = Wallet.createRandom();
        const keystore = await wallet.encrypt(password);
        check();
        const record = {address: wallet.address.toLowerCase(), keystore};
        localStorage.setItem(storageKey(account.id), JSON.stringify(record));
        return record.address;
      })
    );
  }

  function downloadWallet() {
    const record = storedWallet();
    if (!record) throw new Error('请先创建 TapeCircle 钱包');
    const href = URL.createObjectURL(new Blob([record.keystore], {type: 'application/json'}));
    const link = document.createElement('a');
    link.href = href;
    link.download = 'TapeCircle-' + record.address + '.json';
    link.click();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
  }

  function signWithWallet(account, record, prompt, sign) {
    return requestPassword(account, prompt, async (password, check) => {
      const lib = await walletLibrary();
      let wallet;
      try {
        wallet = await lib.Wallet.fromEncryptedJson(record.keystore, password);
      } catch {
        throw new Error('钱包密码不正确');
      }
      check();
      const stored = storedWallet(account);
      if (wallet.address.toLowerCase() !== record.address || stored?.keystore !== record.keystore)
        throw rejected();
      const signature = await sign(wallet, lib);
      check();
      return signature;
    });
  }

  const chainHex = chain => '0x' + chain.toString(16);
  function transaction(request, expectedChain, accountAddress) {
    const allowed = new Set(['from', 'to', 'value', 'data', 'chainId', 'nonce', 'gas', 'gasPrice', 'maxFeePerGas', 'maxPriorityFeePerGas']);
    if (!request || typeof request !== 'object' || Object.keys(request).some(key => !allowed.has(key)) ||
        request.from?.toLowerCase() !== accountAddress || !addressPattern.test(request.to) ||
        Number(request.chainId) !== expectedChain) throw new Error('钱包地址或交易网络不匹配');
    const amount = input => {
      if (typeof input !== 'string' || !/^0x[0-9a-f]{1,64}$/i.test(input))
        throw new Error('交易参数不完整');
      return BigInt(input);
    };
    const nonce = Number(amount(request.nonce));
    const data = request.data ?? '0x';
    if (!Number.isSafeInteger(nonce) || !/^0x(?:[0-9a-f]{2})*$/i.test(data) || data.length > 100_002)
      throw new Error('交易参数无效');
    const tx = {to: request.to, chainId: expectedChain, value: amount(request.value ?? '0x0'),
      data, nonce, gasLimit: amount(request.gas)};
    if (request.maxFeePerGas != null) {
      tx.type = 2;
      tx.maxFeePerGas = amount(request.maxFeePerGas);
      tx.maxPriorityFeePerGas = amount(request.maxPriorityFeePerGas);
      if (request.gasPrice != null || tx.maxPriorityFeePerGas > tx.maxFeePerGas)
        throw new Error('交易费用无效');
    } else {
      if (request.maxPriorityFeePerGas != null) throw new Error('交易费用无效');
      tx.type = 0;
      tx.gasPrice = amount(request.gasPrice);
    }
    return tx;
  }

  function provider(expectedAddress) {
    if (!expectedAddress) return null;
    const account = owner();
    let record;
    try { record = storedWallet(account); }
    catch { return null; }
    if (!record || record.address !== expectedAddress.toLowerCase()) return null;
    let chain = 196;
    return Object.freeze({
      async request({method, params = []}) {
        if (!active(account)) throw rejected();
        if (method === 'eth_accounts' || method === 'eth_requestAccounts') return [record.address];
        if (method === 'eth_chainId') return chainHex(chain);
        if (method === 'wallet_switchEthereumChain') {
          const target = Number(params[0]?.chainId);
          if (!networks[target]) throw Object.assign(new Error('钱包不支持此网络'), {code: 4902});
          chain = target;
          return null;
        }
        if (method === 'personal_sign') {
          const [message, address] = params;
          if (address?.toLowerCase() !== record.address ||
              typeof message !== 'string' || !/^0x(?:[0-9a-f]{2}){1,4096}$/i.test(message))
            throw new Error('签名参数无效');
          const {getBytes, toUtf8String} = await walletLibrary();
          const bytes = getBytes(message);
          return signWithWallet(account, record, {title: '确认钱包签名',
            detail: [['钱包', record.address], ['签名内容', toUtf8String(bytes)]]},
            wallet => wallet.signMessage(bytes));
        }
        if (method === 'eth_sendTransaction') {
          const network = networks[chain];
          const tx = transaction(params[0], chain, record.address);
          const {formatEther, JsonRpcProvider} = await walletLibrary();
          const fee = tx.gasLimit * (tx.gasPrice ?? tx.maxFeePerGas);
          const detail = [['网络', network.name], ['钱包', record.address], ['收款地址或合约', tx.to],
            ['原生币金额', formatEther(tx.value) + ' ' + network.symbol],
            ['网络费上限', formatEther(fee) + ' ' + network.symbol]];
          if (tx.data !== '0x') detail.push(['合约调用数据', tx.data]);
          const signed = await signWithWallet(account, record, {title: '确认钱包交易', detail},
            wallet => wallet.signTransaction(tx));
          if (!active(account)) throw rejected();
          const rpc = new JsonRpcProvider(network.rpc, tx.chainId, {batchMaxCount: 1});
          try {
            const actual = await rpc.getNetwork();
            if (!active(account) || actual.chainId !== BigInt(tx.chainId)) throw rejected();
            return await rpc.send('eth_sendRawTransaction', [signed]);
          } finally {
            rpc.destroy();
          }
        }
        throw Object.assign(new Error('钱包不支持此请求'), {code: 4200});
      },
    });
  }

  window.TapeLocalWallet = Object.freeze({
    address() { try { return storedWallet()?.address || ''; } catch { return ''; } },
    create: createWallet,
    download: downloadWallet,
    provider,
    reset: () => cancelPrompt?.(),
  });
})();

