// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {TestBase} from "./TestBase.sol";
import {IImageRegistry} from "../contracts/interfaces/IImageRegistry.sol";
import {ImageRegistry} from "../contracts/ImageRegistry.sol";
import {AccessPayment} from "../contracts/AccessPayment.sol";
import {CacheAuditRegistry} from "../contracts/CacheAuditRegistry.sol";

/// @title SystemHandler
/// @notice Bounded stateful handler exercising all three contracts and recording
///         independent ghost state for INV-01..INV-04 without modifying production code.
contract SystemHandler is TestBase {
    struct ExpectedAudit {
        uint256 imageId;
        bytes32 modelVersion;
        bytes32 inputDataHash;
        bytes32 reportHash;
        uint64 periodStart;
        uint64 periodEnd;
        uint32 predictedRequestsScaled;
        bool shouldCache;
        address oracle;
        uint64 publishedAt;
        string reportURI;
    }

    address public immutable admin;
    address public immutable pauser;
    ImageRegistry public immutable registry;
    AccessPayment public immutable payment;
    CacheAuditRegistry public immutable audit;

    address[] internal _actors;
    address[] internal _oracles;
    uint256[] internal _imageIds;

    // Independent ghost accounting (INV-01)
    mapping(address => uint256) public ghostBalance;
    uint256 public ghostTotalEarned;
    uint256 public ghostTotalWithdrawn;
    uint256 public ghostForcedEth;

    // Independent access/revocation tracking (INV-02)
    mapping(uint256 => mapping(address => bool)) public ghostRevoked;

    // Independent audit snapshots (INV-04)
    mapping(uint256 => ExpectedAudit) internal _expectedAudits;
    uint256 public ghostAuditCount;

    // Call distribution metrics
    uint256 public successCalls;
    uint256 public expectedReverts;
    uint256 public saltCounter;

    constructor(
        address _admin,
        address _pauser,
        address _initialOracle,
        ImageRegistry _registry,
        AccessPayment _payment,
        CacheAuditRegistry _audit
    ) {
        admin = _admin;
        pauser = _pauser;
        registry = _registry;
        payment = _payment;
        audit = _audit;

        _actors.push(address(0x1001));
        _actors.push(address(0x1002));
        _actors.push(address(0x1003));
        _actors.push(address(0x1004));
        _actors.push(address(0x1005));
        for (uint256 i = 0; i < _actors.length; i++) {
            vm.deal(_actors[i], 100 ether);
        }

        _oracles.push(_initialOracle);
        _oracles.push(address(0x0A02));
        _oracles.push(address(0x0A03));
        _oracles.push(address(0x0A04));

        // Seed 2 initial images with enabled sales so sequences immediately perform diverse operations
        vm.prank(_actors[0]);
        uint256 id1 = registry.registerImage("bafy-seed-1", keccak256("seed-1"));
        _imageIds.push(id1);
        vm.prank(_actors[0]);
        payment.setSale(id1, 0.1 ether, true);

        vm.prank(_actors[1]);
        uint256 id2 = registry.registerImage("bafy-seed-2", keccak256("seed-2"));
        _imageIds.push(id2);
        vm.prank(_actors[1]);
        payment.setSale(id2, 0.2 ether, true);
    }

    function actorCount() external view returns (uint256) {
        return _actors.length;
    }

    function actorAt(uint256 idx) external view returns (address) {
        return _actors[idx];
    }

    function oracleCount() external view returns (uint256) {
        return _oracles.length;
    }

    function oracleAt(uint256 idx) external view returns (address) {
        return _oracles[idx];
    }

    function imageCount() external view returns (uint256) {
        return _imageIds.length;
    }

    function imageIdAt(uint256 idx) external view returns (uint256) {
        return _imageIds[idx];
    }

    function expectedAudit(uint256 auditId) external view returns (ExpectedAudit memory) {
        return _expectedAudits[auditId];
    }

    function _actor(uint256 seed) internal view returns (address) {
        return _actors[seed % _actors.length];
    }

    function _imageId(uint256 seed) internal view returns (uint256) {
        return _imageIds[seed % _imageIds.length];
    }

    // Stateful handler actions

    function action_registerImage(uint256 actorSeed) external {
        if (_imageIds.length >= 12 || registry.paused()) {
            return;
        }
        address owner = _actor(actorSeed);
        saltCounter++;
        vm.prank(owner);
        uint256 id = registry.registerImage("bafy-fuzz-img", keccak256(abi.encodePacked("img", saltCounter)));
        _imageIds.push(id);
        successCalls++;
    }

    function action_suspendImage(uint256 imageSeed) external {
        uint256 id = _imageId(imageSeed);
        if (registry.paused() || registry.getImageStatus(id) != IImageRegistry.ImageStatus.Active) {
            return;
        }
        address owner = registry.ownerOf(id);
        vm.prank(owner);
        registry.suspendImage(id);
        successCalls++;
    }

    function action_activateImage(uint256 imageSeed) external {
        uint256 id = _imageId(imageSeed);
        if (registry.paused() || registry.getImageStatus(id) != IImageRegistry.ImageStatus.Suspended) {
            return;
        }
        address owner = registry.ownerOf(id);
        vm.prank(owner);
        registry.activateImage(id);
        successCalls++;
    }

    function action_setSale(uint256 imageSeed, uint128 priceRaw, bool enabled) external {
        uint256 id = _imageId(imageSeed);
        if (payment.paused() || !registry.isImageActive(id)) {
            return;
        }
        address owner = registry.ownerOf(id);
        uint128 priceWei = enabled ? uint128(bound(uint256(priceRaw), 0.01 ether, 1 ether)) : 0;
        vm.prank(owner);
        payment.setSale(id, priceWei, enabled);
        successCalls++;
    }

    function action_grantAccess(uint256 imageSeed, uint256 userSeed) external {
        uint256 id = _imageId(imageSeed);
        if (payment.paused() || !registry.isImageActive(id)) {
            return;
        }
        address owner = registry.ownerOf(id);
        address user = _actor(userSeed);
        if (user == owner || payment.hasAccess(id, user)) {
            return;
        }
        vm.prank(owner);
        payment.grantAccess(id, user);
        ghostRevoked[id][user] = false;
        successCalls++;
    }

    function action_revokeAccess(uint256 imageSeed, uint256 userSeed) external {
        uint256 id = _imageId(imageSeed);
        address owner = registry.ownerOf(id);
        address user = _actor(userSeed);
        if (user == owner) {
            return;
        }
        // Allowed even while paused or Suspended; catch AccessNotGranted if not currently granted
        vm.prank(owner);
        try payment.revokeAccess(id, user) {
            ghostRevoked[id][user] = true;
            successCalls++;
        } catch {
            expectedReverts++;
        }
    }

    function action_buyAccess(uint256 imageSeed, uint256 buyerSeed) external {
        uint256 id = _imageId(imageSeed);
        if (payment.paused() || !registry.isImageActive(id)) {
            return;
        }
        AccessPayment.SaleTerms memory sale = payment.getSale(id);
        if (!sale.enabled) {
            return;
        }
        address owner = registry.ownerOf(id);
        address buyer = _actor(buyerSeed);
        if (buyer == owner || payment.hasAccess(id, buyer)) {
            return;
        }
        if (buyer.balance < sale.priceWei) {
            vm.deal(buyer, buyer.balance + sale.priceWei);
        }
        uint64 deadline = uint64(block.timestamp + 3600);
        vm.prank(buyer);
        payment.buyAccess{value: sale.priceWei}(id, deadline);
        ghostBalance[owner] += sale.priceWei;
        ghostTotalEarned += sale.priceWei;
        ghostRevoked[id][buyer] = false;
        successCalls++;
    }

    function action_withdraw(uint256 actorSeed, uint8 pctRaw) external {
        if (payment.paused()) {
            return;
        }
        address owner = _actor(actorSeed);
        uint256 avail = payment.balanceOf(owner);
        if (avail == 0) {
            return;
        }
        // Exercise both partial (1..99%) and full (100%) withdrawals
        uint256 pct = bound(uint256(pctRaw), 1, 100);
        uint256 amount = pct == 100 ? avail : (avail * pct) / 100;
        if (amount == 0) {
            amount = 1;
        }
        vm.prank(owner);
        payment.withdraw(amount);
        ghostBalance[owner] -= amount;
        ghostTotalWithdrawn += amount;
        successCalls++;
    }

    function action_forceEth(uint64 weiRaw) external {
        // Simulate forced ETH inflow (e.g. coinbase / selfdestruct) to verify >= solvency invariant
        uint256 extra = bound(uint256(weiRaw), 1, 0.05 ether);
        vm.deal(address(payment), address(payment).balance + extra);
        ghostForcedEth += extra;
        successCalls++;
    }

    function action_togglePause(uint256 contractSeed) external {
        uint256 which = contractSeed % 3;
        if (which == 0) {
            bool isPaused = registry.paused();
            vm.prank(pauser);
            if (isPaused) registry.unpause();
            else registry.pause();
        } else if (which == 1) {
            bool isPaused = payment.paused();
            vm.prank(pauser);
            if (isPaused) payment.unpause();
            else payment.pause();
        } else {
            bool isPaused = audit.paused();
            vm.prank(pauser);
            if (isPaused) audit.unpause();
            else audit.pause();
        }
        successCalls++;
    }

    function action_publishAudit(uint256 imageSeed, uint32 predScaled, bool shouldCache) external {
        if (audit.paused()) {
            return;
        }
        address active = audit.activeOracle();
        uint256 id = _imageId(imageSeed);
        saltCounter++;
        bytes32 modelVer = saltCounter % 2 == 0 ? bytes32("mock-v1.0") : bytes32("mock-v2.0");
        bytes32 inHash = keccak256(abi.encodePacked("in", saltCounter));
        bytes32 repHash = keccak256(abi.encodePacked("rep", saltCounter));
        uint64 pStart = uint64(1_791_158_400 + saltCounter * 60);
        uint64 pEnd = pStart + 86400;
        string memory uri = "ipfs://bafkreia4mqwjm7k7mgyiopxpsnama4pynrrnf3a3xwpryul5xdzps62faa";

        vm.prank(active);
        uint256 auditId = audit.publishAudit(
            CacheAuditRegistry.AuditInput({
                imageId: id,
                modelVersion: modelVer,
                inputDataHash: inHash,
                reportHash: repHash,
                periodStart: pStart,
                periodEnd: pEnd,
                predictedRequestsScaled: predScaled,
                shouldCache: shouldCache,
                reportURI: uri
            })
        );

        ghostAuditCount++;
        _expectedAudits[auditId] = ExpectedAudit({
            imageId: id,
            modelVersion: modelVer,
            inputDataHash: inHash,
            reportHash: repHash,
            periodStart: pStart,
            periodEnd: pEnd,
            predictedRequestsScaled: predScaled,
            shouldCache: shouldCache,
            oracle: active,
            publishedAt: uint64(block.timestamp),
            reportURI: uri
        });
        successCalls++;
    }

    function action_replaceOracle(uint256 oracleSeed) external {
        address current = audit.activeOracle();
        uint256 idx = oracleSeed % _oracles.length;
        address candidate = _oracles[idx];
        if (candidate == current) {
            candidate = _oracles[(idx + 1) % _oracles.length];
        }
        vm.prank(admin);
        audit.replaceOracle(candidate);
        successCalls++;

        // Confirm former oracle immediately loses publishAudit capability
        if (!audit.paused()) {
            saltCounter++;
            vm.prank(current);
            try audit.publishAudit(
                CacheAuditRegistry.AuditInput({
                    imageId: 1,
                    modelVersion: bytes32("mock-v1.0"),
                    inputDataHash: keccak256("x"),
                    reportHash: keccak256(abi.encodePacked("old-oracle", saltCounter)),
                    periodStart: 100,
                    periodEnd: 200,
                    predictedRequestsScaled: 1,
                    shouldCache: false,
                    reportURI: "ipfs://denied"
                })
            ) {
                revert("Former oracle MUST NOT be able to publish");
            } catch {
                expectedReverts++;
            }
        }
    }

    function action_attemptOracleRoleBypass(uint256 methodSeed, uint256 oracleSeed) external {
        bytes32 oracleRole = audit.ORACLE_ROLE();
        address target = _oracles[oracleSeed % _oracles.length];
        uint256 m = methodSeed % 3;

        if (m == 0) {
            vm.prank(admin);
            try audit.grantRole(oracleRole, target) {
                revert("grantRole(ORACLE_ROLE) must revert");
            } catch {
                expectedReverts++;
            }
        } else if (m == 1) {
            vm.prank(admin);
            try audit.revokeRole(oracleRole, audit.activeOracle()) {
                revert("revokeRole(ORACLE_ROLE) must revert");
            } catch {
                expectedReverts++;
            }
        } else {
            address active = audit.activeOracle();
            vm.prank(active);
            try audit.renounceRole(oracleRole, active) {
                revert("renounceRole(ORACLE_ROLE) must revert");
            } catch {
                expectedReverts++;
            }
        }
    }
}

/// @title SystemInvariantsTest
/// @notice Stateful invariant tests verifying INV-01..INV-04 across generated call sequences.
contract SystemInvariantsTest is TestBase {
    address internal constant ADMIN = address(0xA11CE);
    address internal constant PAUSER = address(0xB0B);
    address internal constant INITIAL_ORACLE = address(0x0A01);

    ImageRegistry internal registry;
    AccessPayment internal payment;
    CacheAuditRegistry internal audit;
    SystemHandler internal handler;

    function setUp() public {
        vm.warp(1_795_000_000);
        registry = new ImageRegistry(ADMIN, PAUSER);
        payment = new AccessPayment(address(registry), ADMIN, PAUSER);
        audit = new CacheAuditRegistry(ADMIN, PAUSER, INITIAL_ORACLE);
        handler = new SystemHandler(ADMIN, PAUSER, INITIAL_ORACLE, registry, payment, audit);

        targetContract(address(handler));
        bytes4[] memory selectors = new bytes4[](13);
        selectors[0] = handler.action_registerImage.selector;
        selectors[1] = handler.action_suspendImage.selector;
        selectors[2] = handler.action_activateImage.selector;
        selectors[3] = handler.action_setSale.selector;
        selectors[4] = handler.action_grantAccess.selector;
        selectors[5] = handler.action_revokeAccess.selector;
        selectors[6] = handler.action_buyAccess.selector;
        selectors[7] = handler.action_withdraw.selector;
        selectors[8] = handler.action_forceEth.selector;
        selectors[9] = handler.action_togglePause.selector;
        selectors[10] = handler.action_publishAudit.selector;
        selectors[11] = handler.action_replaceOracle.selector;
        selectors[12] = handler.action_attemptOracleRoleBypass.selector;
        targetSelector(FuzzSelector({addr: address(handler), selectors: selectors}));
    }

    /// @notice INV-01: AccessPayment ETH balance >= sum of all participant balances,
    ///         matching independent ghost accounting.
    function invariant_INV01_AccessPaymentSolvency() public view {
        uint256 onchainSum = 0;
        uint256 ghostSum = 0;
        uint256 count = handler.actorCount();
        for (uint256 i = 0; i < count; i++) {
            address a = handler.actorAt(i);
            uint256 b = payment.balanceOf(a);
            assertEq(b, handler.ghostBalance(a));
            onchainSum += b;
            ghostSum += handler.ghostBalance(a);
        }
        assertEq(onchainSum, handler.ghostTotalEarned() - handler.ghostTotalWithdrawn());
        assertEq(onchainSum, ghostSum);
        assertGe(address(payment).balance, onchainSum);
        assertEq(address(payment).balance, onchainSum + handler.ghostForcedEth());
    }

    /// @notice INV-02: Fail-closed access when image is missing/not Active or either contract is paused,
    ///         and revoked permissions never silently revive without new grant/purchase.
    function invariant_INV02_FailClosedAccessAndRevocationPersistence() public view {
        bool regPaused = registry.paused();
        bool payPaused = payment.paused();
        uint256 imgCount = handler.imageCount();
        uint256 actCount = handler.actorCount();

        // Missing imageId always fails closed
        for (uint256 u = 0; u < actCount; u++) {
            assertFalse(payment.hasAccess(999_999, handler.actorAt(u)));
        }

        for (uint256 i = 0; i < imgCount; i++) {
            uint256 id = handler.imageIdAt(i);
            bool active = registry.getImageStatus(id) == IImageRegistry.ImageStatus.Active;
            address owner = registry.ownerOf(id);

            for (uint256 u = 0; u < actCount; u++) {
                address user = handler.actorAt(u);
                bool access = payment.hasAccess(id, user);

                if (regPaused || payPaused || !active) {
                    assertFalse(access);
                } else if (user == owner) {
                    assertTrue(access);
                } else if (handler.ghostRevoked(id, user)) {
                    // Revoked non-owner must remain denied after activate/unpause
                    assertFalse(access);
                }
            }
        }
    }

    /// @notice INV-03: activeOracle() != address(0) and ORACLE_ROLE is held exclusively
    ///         by the single active oracle across all tracked addresses.
    function invariant_INV03_SingleActiveOracle() public view {
        address active = audit.activeOracle();
        bytes32 oracleRole = audit.ORACLE_ROLE();
        assertTrue(active != address(0));
        assertTrue(audit.hasRole(oracleRole, active));

        uint256 oCount = handler.oracleCount();
        for (uint256 i = 0; i < oCount; i++) {
            address candidate = handler.oracleAt(i);
            assertTrue(audit.hasRole(oracleRole, candidate) == (candidate == active));
        }

        // Non-oracle administrative and user accounts never hold ORACLE_ROLE
        assertFalse(audit.hasRole(oracleRole, ADMIN));
        assertFalse(audit.hasRole(oracleRole, PAUSER));
        uint256 aCount = handler.actorCount();
        for (uint256 i = 0; i < aCount; i++) {
            assertFalse(audit.hasRole(oracleRole, handler.actorAt(i)));
        }
    }

    /// @notice INV-04: Published AuditRecords are strictly immutable against independent ghost snapshots,
    ///         reportHash lookup is bijective, and totalAudits() matches monotonic count.
    function invariant_INV04_AuditImmutabilityAndUniqueness() public view {
        uint256 total = audit.totalAudits();
        assertEq(total, handler.ghostAuditCount());

        for (uint256 id = 1; id <= total; id++) {
            CacheAuditRegistry.AuditRecord memory actual = audit.getAudit(id);
            SystemHandler.ExpectedAudit memory expected = handler.expectedAudit(id);

            assertEq(actual.imageId, expected.imageId);
            assertEq(actual.modelVersion, expected.modelVersion);
            assertEq(actual.inputDataHash, expected.inputDataHash);
            assertEq(actual.reportHash, expected.reportHash);
            assertEq(actual.periodStart, expected.periodStart);
            assertEq(actual.periodEnd, expected.periodEnd);
            assertEq(actual.predictedRequestsScaled, expected.predictedRequestsScaled);
            assertTrue(actual.shouldCache == expected.shouldCache);
            assertEq(actual.oracle, expected.oracle);
            assertEq(actual.publishedAt, expected.publishedAt);
            assertEq(actual.reportURI, expected.reportURI);

            assertEq(audit.getAuditId(actual.reportHash), id);
            assertTrue(audit.isModelRegistered(actual.modelVersion));
        }
    }
}
