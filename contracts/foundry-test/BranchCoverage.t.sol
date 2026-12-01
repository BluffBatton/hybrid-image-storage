// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {IAccessControl} from "@openzeppelin/contracts/access/IAccessControl.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {TestBase} from "./TestBase.sol";
import {IImageRegistry} from "../contracts/interfaces/IImageRegistry.sol";
import {ImageRegistry} from "../contracts/ImageRegistry.sol";
import {AccessPayment} from "../contracts/AccessPayment.sol";
import {CacheAuditRegistry} from "../contracts/CacheAuditRegistry.sol";
import {ReentrantAttacker} from "../contracts/mocks/ReentrantAttacker.sol";

/// @title BranchCoverageTest
/// @notice Isolated Foundry Solidity test suite measuring real branch coverage (BRDA/BRF/BRH)
///         for ImageRegistry, AccessPayment, and CacheAuditRegistry without duplicating contracts.
contract BranchCoverageTest is TestBase {
    address internal constant ADMIN = address(0xA11CE);
    address internal constant PAUSER = address(0xB0B);
    address internal constant ORACLE = address(0x0A1E);
    address internal constant NEW_ORACLE = address(0x0A2E);
    address internal constant OWNER = address(0x1001);
    address internal constant BUYER = address(0x2002);
    address internal constant OTHER = address(0x3003);

    string internal constant CID_1 = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi";
    bytes32 internal constant HASH_1 = keccak256("synthetic-image-1");
    bytes32 internal constant MODEL_V1 = bytes32("mock-v1.0");
    bytes32 internal constant INPUT_HASH_1 = keccak256("features-1");
    bytes32 internal constant REPORT_HASH_1 = keccak256("report-1");
    bytes32 internal constant REPORT_HASH_2 = keccak256("report-2");
    string internal constant REPORT_URI_1 = "ipfs://bafkreia4mqwjm7k7mgyiopxpsnama4pynrrnf3a3xwpryul5xdzps62faa";

    ImageRegistry internal registry;
    AccessPayment internal payment;
    CacheAuditRegistry internal audit;

    function setUp() public {
        vm.warp(1_795_000_000);
        registry = new ImageRegistry(ADMIN, PAUSER);
        payment = new AccessPayment(address(registry), ADMIN, PAUSER);
        audit = new CacheAuditRegistry(ADMIN, PAUSER, ORACLE);
        vm.deal(BUYER, 10 ether);
        vm.deal(OTHER, 10 ether);
        vm.deal(OWNER, 10 ether);
    }

    // ImageRegistry branch coverage

    function test_ImageRegistry_ConstructorZeroAddressBranches() public {
        vm.expectRevert(ImageRegistry.InvalidAddress.selector);
        new ImageRegistry(address(0), PAUSER);

        vm.expectRevert(ImageRegistry.InvalidAddress.selector);
        new ImageRegistry(ADMIN, address(0));
    }

    function test_ImageRegistry_RegisterValidationAndViews() public {
        vm.expectRevert(ImageRegistry.InvalidImageData.selector);
        vm.prank(OWNER);
        registry.registerImage("", HASH_1);

        bytes memory overMax = new bytes(129);
        for (uint256 i = 0; i < 129; i++) {
            overMax[i] = "a";
        }
        vm.expectRevert(ImageRegistry.InvalidImageData.selector);
        vm.prank(OWNER);
        registry.registerImage(string(overMax), HASH_1);

        vm.expectRevert(ImageRegistry.InvalidImageData.selector);
        vm.prank(OWNER);
        registry.registerImage(CID_1, bytes32(0));

        assertFalse(registry.exists(1));
        assertFalse(registry.isImageActive(1));
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.ImageNotFound.selector, 1));
        registry.getImage(1);
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.ImageNotFound.selector, 1));
        registry.ownerOf(1);
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.ImageNotFound.selector, 1));
        registry.getImageStatus(1);

        vm.prank(OWNER);
        uint256 id = registry.registerImage(CID_1, HASH_1);
        assertEq(id, 1);
        assertEq(registry.totalImages(), 1);
        assertTrue(registry.exists(1));
        assertTrue(registry.isImageActive(1));
        assertEq(registry.ownerOf(1), OWNER);
        assertEq(uint256(registry.getImageStatus(1)), uint256(IImageRegistry.ImageStatus.Active));
        assertEq(registry.getImage(1).cid, CID_1);
    }

    function test_ImageRegistry_FsmTransitionsAndPauseBranches() public {
        vm.prank(OWNER);
        uint256 id = registry.registerImage(CID_1, HASH_1);

        // Invalid transition Active -> Active
        vm.expectRevert(
            abi.encodeWithSelector(
                ImageRegistry.InvalidImageTransition.selector,
                id,
                IImageRegistry.ImageStatus.Active,
                IImageRegistry.ImageStatus.Active
            )
        );
        vm.prank(OWNER);
        registry.activateImage(id);

        // Unauthorized suspend
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.NotOwner.selector, id, OTHER));
        vm.prank(OTHER);
        registry.suspendImage(id);

        // Valid Active -> Suspended
        vm.prank(OWNER);
        registry.suspendImage(id);
        assertFalse(registry.isImageActive(id));

        // Invalid transition Suspended -> Suspended
        vm.expectRevert(
            abi.encodeWithSelector(
                ImageRegistry.InvalidImageTransition.selector,
                id,
                IImageRegistry.ImageStatus.Suspended,
                IImageRegistry.ImageStatus.Suspended
            )
        );
        vm.prank(OWNER);
        registry.suspendImage(id);

        // Unauthorized activate
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.NotOwner.selector, id, OTHER));
        vm.prank(OTHER);
        registry.activateImage(id);

        // Valid Suspended -> Active
        vm.prank(OWNER);
        registry.activateImage(id);
        assertTrue(registry.isImageActive(id));

        // Unregistered suspend/activate
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.ImageNotFound.selector, 99));
        vm.prank(OWNER);
        registry.suspendImage(99);
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.ImageNotFound.selector, 99));
        vm.prank(OWNER);
        registry.activateImage(99);

        // Pause & unpause branches
        vm.expectRevert(
            abi.encodeWithSelector(
                IAccessControl.AccessControlUnauthorizedAccount.selector,
                OTHER,
                registry.PAUSER_ROLE()
            )
        );
        vm.prank(OTHER);
        registry.pause();

        vm.prank(PAUSER);
        registry.pause();
        assertFalse(registry.isImageActive(id));

        vm.expectRevert(Pausable.EnforcedPause.selector);
        vm.prank(OWNER);
        registry.registerImage(CID_1, HASH_1);

        vm.expectRevert(Pausable.EnforcedPause.selector);
        vm.prank(OWNER);
        registry.suspendImage(id);

        vm.expectRevert(Pausable.EnforcedPause.selector);
        vm.prank(OWNER);
        registry.activateImage(id);

        vm.prank(PAUSER);
        registry.unpause();
        assertTrue(registry.isImageActive(id));
    }

    // AccessPayment branch coverage

    function test_AccessPayment_ConstructorZeroAddressBranches() public {
        vm.expectRevert(AccessPayment.InvalidAddress.selector);
        new AccessPayment(address(0), ADMIN, PAUSER);

        vm.expectRevert(AccessPayment.InvalidAddress.selector);
        new AccessPayment(address(registry), address(0), PAUSER);

        vm.expectRevert(AccessPayment.InvalidAddress.selector);
        new AccessPayment(address(registry), ADMIN, address(0));
    }

    function test_AccessPayment_SaleGrantRevokeAndHasAccessBranches() public {
        vm.prank(OWNER);
        uint256 id = registry.registerImage(CID_1, HASH_1);

        // onlyImageOwner branches
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.ImageNotFound.selector, 99));
        vm.prank(OWNER);
        payment.setSale(99, 1 ether, true);

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.NotOwner.selector, id, OTHER));
        vm.prank(OTHER);
        payment.setSale(id, 1 ether, true);

        // setSale validation branches
        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(OWNER);
        payment.setSale(id, 0, true);

        vm.prank(OWNER);
        payment.setSale(id, 0, false);
        assertFalse(payment.getSale(id).enabled);

        vm.prank(OWNER);
        payment.setSale(id, 0.1 ether, true);
        assertEq(payment.getSale(id).priceWei, 0.1 ether);
        assertTrue(payment.getSale(id).enabled);

        // grantAccess validation branches
        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(OWNER);
        payment.grantAccess(id, address(0));

        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(OWNER);
        payment.grantAccess(id, OWNER);

        vm.prank(OWNER);
        payment.grantAccess(id, OTHER);
        assertTrue(payment.hasAccess(id, OTHER));
        assertTrue(payment.hasAccess(id, OWNER));
        assertFalse(payment.hasAccess(id, BUYER));
        assertFalse(payment.hasAccess(id, address(0)));

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AlreadyHasAccess.selector, id, OTHER));
        vm.prank(OWNER);
        payment.grantAccess(id, OTHER);

        // revokeAccess branches
        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(OWNER);
        payment.revokeAccess(id, address(0));

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AccessNotGranted.selector, id, BUYER));
        vm.prank(OWNER);
        payment.revokeAccess(id, BUYER);

        // Suspended image branches for setSale, grantAccess, hasAccess, revokeAccess
        vm.prank(OWNER);
        registry.suspendImage(id);
        assertFalse(payment.hasAccess(id, OTHER));

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.ImageNotActive.selector, id));
        vm.prank(OWNER);
        payment.setSale(id, 0.2 ether, true);

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.ImageNotActive.selector, id));
        vm.prank(OWNER);
        payment.grantAccess(id, BUYER);

        // revokeAccess works while Suspended
        vm.prank(OWNER);
        payment.revokeAccess(id, OTHER);

        vm.prank(OWNER);
        registry.activateImage(id);
        assertFalse(payment.hasAccess(id, OTHER));
    }

    function test_AccessPayment_BuyWithdrawReentrancyAndPauseBranches() public {
        vm.prank(OWNER);
        uint256 id = registry.registerImage(CID_1, HASH_1);
        uint64 deadline = uint64(block.timestamp + 100);

        // Deadline expired
        vm.expectRevert(
            abi.encodeWithSelector(
                AccessPayment.DeadlineExpired.selector,
                uint64(block.timestamp - 1),
                uint64(block.timestamp)
            )
        );
        vm.prank(BUYER);
        payment.buyAccess{value: 0.1 ether}(id, uint64(block.timestamp - 1));

        // ImageNotFound
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.ImageNotFound.selector, 99));
        vm.prank(BUYER);
        payment.buyAccess{value: 0.1 ether}(99, deadline);

        // ImageNotActive
        vm.prank(OWNER);
        registry.suspendImage(id);
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.ImageNotActive.selector, id));
        vm.prank(BUYER);
        payment.buyAccess{value: 0.1 ether}(id, deadline);
        vm.prank(OWNER);
        registry.activateImage(id);

        // Owner buying own image
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AlreadyHasAccess.selector, id, OWNER));
        vm.prank(OWNER);
        payment.buyAccess{value: 0.1 ether}(id, deadline);

        // SaleDisabled
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.SaleDisabled.selector, id));
        vm.prank(BUYER);
        payment.buyAccess{value: 0.1 ether}(id, deadline);

        // Enable sale & WrongPayment
        vm.prank(OWNER);
        payment.setSale(id, 0.1 ether, true);
        vm.expectRevert(
            abi.encodeWithSelector(AccessPayment.WrongPayment.selector, 0.1 ether, 0.05 ether)
        );
        vm.prank(BUYER);
        payment.buyAccess{value: 0.05 ether}(id, deadline);

        // Successful buyAccess & duplicate buyAccess
        vm.prank(BUYER);
        payment.buyAccess{value: 0.1 ether}(id, deadline);
        assertEq(payment.balanceOf(OWNER), 0.1 ether);

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AlreadyHasAccess.selector, id, BUYER));
        vm.prank(BUYER);
        payment.buyAccess{value: 0.1 ether}(id, deadline);

        // Withdraw validation branches
        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(OWNER);
        payment.withdraw(0);

        vm.expectRevert(
            abi.encodeWithSelector(AccessPayment.InsufficientBalance.selector, 0.1 ether, 0.2 ether)
        );
        vm.prank(OWNER);
        payment.withdraw(0.2 ether);

        // Successful partial withdraw
        vm.prank(OWNER);
        payment.withdraw(0.04 ether);
        assertEq(payment.balanceOf(OWNER), 0.06 ether);

        // Reentrancy & TransferFailed branches via ReentrantAttacker
        ReentrantAttacker attacker = new ReentrantAttacker(address(registry), address(payment));
        uint256 attackerImg = attacker.registerAndEnableSale(CID_1, HASH_1, 0.05 ether);
        vm.prank(BUYER);
        payment.buyAccess{value: 0.05 ether}(attackerImg, deadline);

        attacker.configureAttack(true, 0.02 ether);
        attacker.triggerWithdraw(0.02 ether);
        assertTrue(attacker.reentryBlocked());
        assertEq(attacker.reentryAttempts(), 1);

        attacker.setRejectEth(true);
        vm.expectRevert(AccessPayment.TransferFailed.selector);
        attacker.triggerWithdraw(0.03 ether);

        // Pause & unpause branches
        vm.prank(PAUSER);
        payment.pause();
        assertFalse(payment.hasAccess(id, BUYER));

        vm.expectRevert(Pausable.EnforcedPause.selector);
        vm.prank(OWNER);
        payment.withdraw(0.06 ether);

        // revokeAccess allowed while paused
        vm.prank(OWNER);
        payment.revokeAccess(id, BUYER);

        vm.prank(PAUSER);
        payment.unpause();
        assertFalse(payment.hasAccess(id, BUYER));
    }

    // CacheAuditRegistry branch coverage

    function _validAudit() internal pure returns (CacheAuditRegistry.AuditInput memory) {
        return CacheAuditRegistry.AuditInput({
            imageId: 1,
            modelVersion: MODEL_V1,
            inputDataHash: INPUT_HASH_1,
            reportHash: REPORT_HASH_1,
            periodStart: 1_791_158_400,
            periodEnd: 1_791_244_800,
            predictedRequestsScaled: 20429,
            shouldCache: true,
            reportURI: REPORT_URI_1
        });
    }

    function test_CacheAuditRegistry_ConstructorAndPublishBranches() public {
        vm.expectRevert(CacheAuditRegistry.InvalidAddress.selector);
        new CacheAuditRegistry(address(0), PAUSER, ORACLE);

        vm.expectRevert(CacheAuditRegistry.InvalidAddress.selector);
        new CacheAuditRegistry(ADMIN, address(0), ORACLE);

        vm.expectRevert(CacheAuditRegistry.InvalidAddress.selector);
        new CacheAuditRegistry(ADMIN, PAUSER, address(0));

        // All InvalidReport validation branches (fresh memory copy per check)
        CacheAuditRegistry.AuditInput memory bad = _validAudit();
        bad.imageId = 0;
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bad = _validAudit();
        bad.modelVersion = bytes32(0);
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bad = _validAudit();
        bad.inputDataHash = bytes32(0);
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bad = _validAudit();
        bad.reportHash = bytes32(0);
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bad = _validAudit();
        bad.reportURI = "";
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bytes memory longUri = new bytes(257);
        for (uint256 i = 0; i < 257; i++) {
            longUri[i] = "u";
        }
        bad = _validAudit();
        bad.reportURI = string(longUri);
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bad = _validAudit();
        bad.periodStart = 0;
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        bad = _validAudit();
        bad.periodEnd = bad.periodStart;
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(bad);

        // Valid first publication (registers new modelVersion)
        CacheAuditRegistry.AuditInput memory valid = _validAudit();
        vm.prank(ORACLE);
        uint256 id1 = audit.publishAudit(valid);
        assertEq(id1, 1);
        assertEq(audit.totalAudits(), 1);
        assertEq(audit.getAuditId(REPORT_HASH_1), 1);
        assertTrue(audit.isModelRegistered(MODEL_V1));
        assertEq(audit.getAudit(1).oracle, ORACLE);

        // DuplicateReport branch
        vm.expectRevert(
            abi.encodeWithSelector(CacheAuditRegistry.DuplicateReport.selector, REPORT_HASH_1)
        );
        vm.prank(ORACLE);
        audit.publishAudit(valid);

        // Second publication with already-known modelVersion (false branch of !_knownModels)
        CacheAuditRegistry.AuditInput memory second = _validAudit();
        second.reportHash = REPORT_HASH_2;
        second.predictedRequestsScaled = 0;
        second.shouldCache = false;
        vm.prank(ORACLE);
        uint256 id2 = audit.publishAudit(second);
        assertEq(id2, 2);

        // AuditNotFound branches (0 and >= _nextAuditId)
        vm.expectRevert(abi.encodeWithSelector(CacheAuditRegistry.AuditNotFound.selector, 0));
        audit.getAudit(0);
        vm.expectRevert(abi.encodeWithSelector(CacheAuditRegistry.AuditNotFound.selector, 3));
        audit.getAudit(3);
    }

    function test_CacheAuditRegistry_OracleReplacementRoleGuardsAndPauseBranches() public {
        bytes32 oracleRole = audit.ORACLE_ROLE();
        bytes32 pauserRole = audit.PAUSER_ROLE();

        // replaceOracle invalid branches
        vm.expectRevert(CacheAuditRegistry.InvalidAddress.selector);
        vm.prank(ADMIN);
        audit.replaceOracle(address(0));

        vm.expectRevert(
            abi.encodeWithSelector(CacheAuditRegistry.SameOracleAddress.selector, ORACLE)
        );
        vm.prank(ADMIN);
        audit.replaceOracle(ORACLE);

        // Direct AccessControl guards for ORACLE_ROLE
        vm.expectRevert(CacheAuditRegistry.UseOracleManagementFunctions.selector);
        vm.prank(ADMIN);
        audit.grantRole(oracleRole, NEW_ORACLE);

        vm.expectRevert(CacheAuditRegistry.UseOracleManagementFunctions.selector);
        vm.prank(ADMIN);
        audit.revokeRole(oracleRole, ORACLE);

        vm.expectRevert(CacheAuditRegistry.UseOracleManagementFunctions.selector);
        vm.prank(ORACLE);
        audit.renounceRole(oracleRole, ORACLE);

        // Non-oracle role management works normally (false branches of role == ORACLE_ROLE)
        vm.prank(ADMIN);
        audit.grantRole(pauserRole, OTHER);
        assertTrue(audit.hasRole(pauserRole, OTHER));
        vm.prank(ADMIN);
        audit.revokeRole(pauserRole, OTHER);
        assertFalse(audit.hasRole(pauserRole, OTHER));
        vm.prank(PAUSER);
        audit.renounceRole(pauserRole, PAUSER);
        assertFalse(audit.hasRole(pauserRole, PAUSER));

        // Restore PAUSER and verify pause + replaceOracle + unpause
        vm.prank(ADMIN);
        audit.grantRole(pauserRole, PAUSER);

        vm.prank(PAUSER);
        audit.pause();

        vm.prank(ADMIN);
        audit.replaceOracle(NEW_ORACLE);
        assertEq(audit.activeOracle(), NEW_ORACLE);

        vm.prank(PAUSER);
        audit.unpause();
        assertFalse(audit.paused());
    }
}
