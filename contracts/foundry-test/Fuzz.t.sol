// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {IAccessControl} from "@openzeppelin/contracts/access/IAccessControl.sol";
import {TestBase} from "./TestBase.sol";
import {IImageRegistry} from "../contracts/interfaces/IImageRegistry.sol";
import {ImageRegistry} from "../contracts/ImageRegistry.sol";
import {AccessPayment} from "../contracts/AccessPayment.sol";
import {CacheAuditRegistry} from "../contracts/CacheAuditRegistry.sol";

/// @title FuzzTest
/// @notice Stateless Foundry fuzz tests (OPT-1) for ImageRegistry, AccessPayment,
///         and CacheAuditRegistry covering valid, boundary, and negative inputs.
contract FuzzTest is TestBase {
    address internal constant ADMIN = address(0xA11CE);
    address internal constant PAUSER = address(0xB0B);
    address internal constant ORACLE = address(0x0A1E);

    ImageRegistry internal registry;
    AccessPayment internal payment;
    CacheAuditRegistry internal audit;

    function setUp() public {
        vm.warp(1_795_000_000);
        registry = new ImageRegistry(ADMIN, PAUSER);
        payment = new AccessPayment(address(registry), ADMIN, PAUSER);
        audit = new CacheAuditRegistry(ADMIN, PAUSER, ORACLE);
    }

    function _asciiString(uint256 len, bytes1 ch) internal pure returns (string memory) {
        bytes memory buf = new bytes(len);
        for (uint256 i = 0; i < len; i++) {
            buf[i] = ch;
        }
        return string(buf);
    }

    function _validActor(address raw) internal pure returns (address) {
        if (raw == address(0) || raw == ADMIN || raw == PAUSER || raw == ORACLE || uint160(raw) < 0x100) {
            return address(uint160(0x1000 + (uint256(uint160(raw)) % 10000)));
        }
        return raw;
    }

    // ImageRegistry fuzz tests

    function testFuzz_ImageRegistry_RegisterMetadataAndTransitions(
        address ownerRaw,
        uint8 cidLenRaw,
        bytes32 hash1,
        bytes32 hash2,
        uint8 toggles
    ) public {
        address owner = _validActor(ownerRaw);
        uint256 cidLen = bound(uint256(cidLenRaw), 1, registry.MAX_CID_LENGTH());
        vm.assume(hash1 != bytes32(0) && hash2 != bytes32(0));

        string memory cid1 = _asciiString(cidLen, "c");
        string memory cid2 = _asciiString(cidLen, "d");

        vm.prank(owner);
        uint256 id1 = registry.registerImage(cid1, hash1);
        vm.prank(owner);
        uint256 id2 = registry.registerImage(cid2, hash2);

        assertEq(id1, 1);
        assertEq(id2, 2);
        assertTrue(id1 != id2);
        assertEq(registry.totalImages(), 2);

        ImageRegistry.ImageRecord memory rec = registry.getImage(id1);
        assertEq(rec.owner, owner);
        assertEq(rec.originalHash, hash1);
        assertEq(rec.cid, cid1);
        assertEq(uint256(rec.status), uint256(IImageRegistry.ImageStatus.Active));

        // Perform valid alternating transitions and confirm immutable metadata never changes
        uint256 steps = bound(uint256(toggles), 1, 6);
        bool active = true;
        for (uint256 i = 0; i < steps; i++) {
            vm.prank(owner);
            if (active) {
                registry.suspendImage(id1);
                active = false;
                assertFalse(registry.isImageActive(id1));
            } else {
                registry.activateImage(id1);
                active = true;
                assertTrue(registry.isImageActive(id1));
            }
        }

        ImageRegistry.ImageRecord memory afterRec = registry.getImage(id1);
        assertEq(afterRec.owner, owner);
        assertEq(afterRec.originalHash, hash1);
        assertEq(afterRec.registeredAt, rec.registeredAt);
        assertEq(afterRec.cid, cid1);
    }

    function testFuzz_ImageRegistry_RejectsInvalidDataUnauthorizedAndInvalidTransitions(
        address ownerRaw,
        address otherRaw,
        uint16 overLenRaw,
        uint256 missingId
    ) public {
        address owner = _validActor(ownerRaw);
        address other = _validActor(otherRaw);
        if (other == owner) {
            other = address(uint160(owner) + 1);
        }

        // Empty CID and zero hash rejected
        vm.expectRevert(ImageRegistry.InvalidImageData.selector);
        vm.prank(owner);
        registry.registerImage("", keccak256("h"));

        vm.expectRevert(ImageRegistry.InvalidImageData.selector);
        vm.prank(owner);
        registry.registerImage("cid", bytes32(0));

        // Over-length CID (> 128 bytes) rejected
        uint256 badLen = bound(uint256(overLenRaw), registry.MAX_CID_LENGTH() + 1, 300);
        vm.expectRevert(ImageRegistry.InvalidImageData.selector);
        vm.prank(owner);
        registry.registerImage(_asciiString(badLen, "x"), keccak256("h"));

        // Register valid image #1
        vm.prank(owner);
        uint256 id = registry.registerImage("valid-cid-1", keccak256("img"));

        // Unauthorized suspend rejected
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.NotOwner.selector, id, other));
        vm.prank(other);
        registry.suspendImage(id);

        // Invalid transition Active -> Active rejected
        vm.expectRevert(
            abi.encodeWithSelector(
                ImageRegistry.InvalidImageTransition.selector,
                id,
                IImageRegistry.ImageStatus.Active,
                IImageRegistry.ImageStatus.Active
            )
        );
        vm.prank(owner);
        registry.activateImage(id);

        // Suspend then verify Suspended -> Suspended rejected and unauthorized activate rejected
        vm.prank(owner);
        registry.suspendImage(id);

        vm.expectRevert(
            abi.encodeWithSelector(
                ImageRegistry.InvalidImageTransition.selector,
                id,
                IImageRegistry.ImageStatus.Suspended,
                IImageRegistry.ImageStatus.Suspended
            )
        );
        vm.prank(owner);
        registry.suspendImage(id);

        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.NotOwner.selector, id, other));
        vm.prank(other);
        registry.activateImage(id);

        // Missing ID rejected
        uint256 badId = missingId == id ? id + 1 : missingId;
        vm.expectRevert(abi.encodeWithSelector(ImageRegistry.ImageNotFound.selector, badId));
        registry.ownerOf(badId);
    }

    // AccessPayment fuzz tests

    function testFuzz_AccessPayment_BuyWithdrawAndOwnerIsolation(
        uint128 price1Raw,
        uint128 price2Raw,
        uint128 partialRaw,
        uint32 deadlineOffset
    ) public {
        address owner1 = address(0x1101);
        address owner2 = address(0x1102);
        address buyer = address(0x2201);

        uint128 price1 = uint128(bound(uint256(price1Raw), 1, 5 ether));
        uint128 price2 = uint128(bound(uint256(price2Raw), 1, 5 ether));
        uint64 deadline = uint64(block.timestamp + bound(uint256(deadlineOffset), 0, 30 days));

        vm.prank(owner1);
        uint256 id1 = registry.registerImage("cid-1", keccak256("img-1"));
        vm.prank(owner2);
        uint256 id2 = registry.registerImage("cid-2", keccak256("img-2"));

        vm.prank(owner1);
        payment.setSale(id1, price1, true);
        vm.prank(owner2);
        payment.setSale(id2, price2, true);

        vm.deal(buyer, uint256(price1) * 2 + uint256(price2));

        // Buyer has no access beforehand
        assertFalse(payment.hasAccess(id1, buyer));
        assertFalse(payment.hasAccess(id2, buyer));

        vm.prank(buyer);
        payment.buyAccess{value: price1}(id1, deadline);
        vm.prank(buyer);
        payment.buyAccess{value: price2}(id2, deadline);

        assertTrue(payment.hasAccess(id1, buyer));
        assertTrue(payment.hasAccess(id2, buyer));
        assertEq(payment.balanceOf(owner1), price1);
        assertEq(payment.balanceOf(owner2), price2);

        // Duplicate purchase rejected
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AlreadyHasAccess.selector, id1, buyer));
        vm.prank(buyer);
        payment.buyAccess{value: price1}(id1, deadline);

        // Over-withdrawal rejected
        vm.expectRevert(
            abi.encodeWithSelector(AccessPayment.InsufficientBalance.selector, price1, uint256(price1) + 1)
        );
        vm.prank(owner1);
        payment.withdraw(uint256(price1) + 1);

        // Partial (if price1 > 1) and full withdrawal for owner1; owner2 balance remains untouched
        uint256 owner1EthBefore = owner1.balance;
        if (price1 > 1) {
            uint256 partialAmt = bound(uint256(partialRaw), 1, uint256(price1) - 1);
            vm.prank(owner1);
            payment.withdraw(partialAmt);
            assertEq(payment.balanceOf(owner1), uint256(price1) - partialAmt);
            assertEq(payment.balanceOf(owner2), price2);

            vm.prank(owner1);
            payment.withdraw(uint256(price1) - partialAmt);
        } else {
            vm.prank(owner1);
            payment.withdraw(price1);
        }

        assertEq(payment.balanceOf(owner1), 0);
        assertEq(owner1.balance, owner1EthBefore + price1);
        assertEq(payment.balanceOf(owner2), price2);
        assertGe(address(payment).balance, payment.balanceOf(owner1) + payment.balanceOf(owner2));
    }

    function testFuzz_AccessPayment_NegativePaymentsDeadlinesAndUpperBounds(
        uint128 priceRaw,
        uint128 wrongPayRaw,
        uint64 pastDelta
    ) public {
        address owner = address(0x1103);
        address buyer = address(0x2202);
        address intruder = address(0x3301);

        vm.prank(owner);
        uint256 id = registry.registerImage("cid-neg", keccak256("img-neg"));

        // Zero price with enabled=true rejected
        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(owner);
        payment.setSale(id, 0, true);

        // Unauthorized setSale rejected
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.NotOwner.selector, id, intruder));
        vm.prank(intruder);
        payment.setSale(id, 1 ether, true);

        // Upper uint128 boundary price accepted by setSale
        vm.prank(owner);
        payment.setSale(id, type(uint128).max, true);
        assertEq(payment.getSale(id).priceWei, type(uint128).max);

        // Set fuzzed price and test exact WrongPayment & DeadlineExpired
        uint128 price = uint128(bound(uint256(priceRaw), 1, 10 ether));
        vm.prank(owner);
        payment.setSale(id, price, true);

        uint256 wrongValue = bound(uint256(wrongPayRaw), 0, 12 ether);
        if (wrongValue == price) {
            wrongValue = uint256(price) + 1;
        }
        vm.deal(buyer, wrongValue + uint256(price));

        uint64 validDeadline = uint64(block.timestamp + 600);
        vm.expectRevert(abi.encodeWithSelector(AccessPayment.WrongPayment.selector, price, wrongValue));
        vm.prank(buyer);
        payment.buyAccess{value: wrongValue}(id, validDeadline);

        uint64 delta = uint64(bound(uint256(pastDelta), 1, 1_000_000));
        uint64 expiredDeadline = uint64(block.timestamp) - delta;
        vm.expectRevert(
            abi.encodeWithSelector(
                AccessPayment.DeadlineExpired.selector,
                expiredDeadline,
                uint64(block.timestamp)
            )
        );
        vm.prank(buyer);
        payment.buyAccess{value: price}(id, expiredDeadline);

        // Zero withdrawal rejected
        vm.expectRevert(AccessPayment.InvalidParameters.selector);
        vm.prank(owner);
        payment.withdraw(0);
    }

    function testFuzz_AccessPayment_GrantRevokeAndRepurchase(
        address userRaw,
        uint128 priceRaw
    ) public {
        address owner = address(0x1104);
        address user = _validActor(userRaw);
        if (user == owner) {
            user = address(0x2204);
        }
        uint128 price = uint128(bound(uint256(priceRaw), 1, 2 ether));

        vm.prank(owner);
        uint256 id = registry.registerImage("cid-gr", keccak256("img-gr"));
        vm.prank(owner);
        payment.setSale(id, price, true);

        vm.prank(owner);
        payment.grantAccess(id, user);
        assertTrue(payment.hasAccess(id, user));

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AlreadyHasAccess.selector, id, user));
        vm.prank(owner);
        payment.grantAccess(id, user);

        vm.prank(owner);
        payment.revokeAccess(id, user);
        assertFalse(payment.hasAccess(id, user));

        vm.expectRevert(abi.encodeWithSelector(AccessPayment.AccessNotGranted.selector, id, user));
        vm.prank(owner);
        payment.revokeAccess(id, user);

        // Revoked user can purchase access cleanly afterwards
        vm.deal(user, price);
        vm.prank(user);
        payment.buyAccess{value: price}(id, uint64(block.timestamp + 300));
        assertTrue(payment.hasAccess(id, user));
    }

    // CacheAuditRegistry fuzz tests

    function testFuzz_CacheAuditRegistry_PublishValid(
        uint256 imageIdRaw,
        bytes32 modelVersion,
        bytes32 inputDataHash,
        bytes32 reportHash,
        uint64 periodStartRaw,
        uint32 periodDurationRaw,
        uint32 predictedRequestsScaled,
        bool shouldCache,
        uint16 uriLenRaw
    ) public {
        vm.assume(modelVersion != bytes32(0) && inputDataHash != bytes32(0) && reportHash != bytes32(0));
        uint64 pStart = uint64(bound(uint256(periodStartRaw), 1, uint256(type(uint64).max) - 1));
        uint64 pEnd = pStart + uint64(bound(uint256(periodDurationRaw), 1, type(uint64).max - pStart));

        CacheAuditRegistry.AuditInput memory inp = CacheAuditRegistry.AuditInput({
            imageId: bound(imageIdRaw, 1, type(uint256).max),
            modelVersion: modelVersion,
            inputDataHash: inputDataHash,
            reportHash: reportHash,
            periodStart: pStart,
            periodEnd: pEnd,
            predictedRequestsScaled: predictedRequestsScaled,
            shouldCache: shouldCache,
            reportURI: _asciiString(bound(uint256(uriLenRaw), 1, audit.MAX_REPORT_URI_LENGTH()), "u")
        });

        vm.prank(ORACLE);
        uint256 auditId = audit.publishAudit(inp);

        assertEq(auditId, 1);
        assertEq(audit.getAuditId(inp.reportHash), 1);
        assertTrue(audit.isModelRegistered(inp.modelVersion));

        CacheAuditRegistry.AuditRecord memory rec = audit.getAudit(1);
        assertEq(rec.imageId, inp.imageId);
        assertEq(rec.modelVersion, inp.modelVersion);
        assertEq(rec.inputDataHash, inp.inputDataHash);
        assertEq(rec.reportHash, inp.reportHash);
        assertEq(rec.periodStart, inp.periodStart);
        assertEq(rec.periodEnd, inp.periodEnd);
        assertEq(rec.predictedRequestsScaled, inp.predictedRequestsScaled);
        assertTrue(rec.shouldCache == inp.shouldCache);
        assertEq(rec.oracle, ORACLE);
        assertEq(rec.publishedAt, block.timestamp);
        assertEq(rec.reportURI, inp.reportURI);
    }

    function testFuzz_CacheAuditRegistry_ZeroAndUint32MaxBoundaries(
        uint256 imageIdRaw,
        bytes32 modelVersion,
        bytes32 inputDataHash,
        bytes32 reportHash
    ) public {
        vm.assume(modelVersion != bytes32(0) && inputDataHash != bytes32(0) && reportHash != bytes32(0));
        uint256 imageId = bound(imageIdRaw, 1, type(uint256).max);
        bytes32 maxHash = keccak256(abi.encodePacked("max", reportHash));
        vm.assume(maxHash != reportHash);

        vm.prank(ORACLE);
        uint256 zeroId = audit.publishAudit(
            CacheAuditRegistry.AuditInput({
                imageId: imageId,
                modelVersion: modelVersion,
                inputDataHash: inputDataHash,
                reportHash: reportHash,
                periodStart: 1,
                periodEnd: 2,
                predictedRequestsScaled: 0,
                shouldCache: false,
                reportURI: "ipfs://zero"
            })
        );
        assertEq(audit.getAudit(zeroId).predictedRequestsScaled, 0);
        assertFalse(audit.getAudit(zeroId).shouldCache);

        vm.prank(ORACLE);
        uint256 maxId = audit.publishAudit(
            CacheAuditRegistry.AuditInput({
                imageId: imageId,
                modelVersion: modelVersion,
                inputDataHash: inputDataHash,
                reportHash: maxHash,
                periodStart: 1,
                periodEnd: type(uint64).max,
                predictedRequestsScaled: type(uint32).max,
                shouldCache: true,
                reportURI: "ipfs://max"
            })
        );
        assertEq(audit.getAudit(maxId).predictedRequestsScaled, type(uint32).max);
        assertTrue(audit.getAudit(maxId).shouldCache);
    }

    function _sampleAudit(bytes32 reportHash, uint64 pStart, uint64 pEnd, string memory uri)
        internal
        pure
        returns (CacheAuditRegistry.AuditInput memory)
    {
        return CacheAuditRegistry.AuditInput({
            imageId: 1,
            modelVersion: bytes32("mock-v1.0"),
            inputDataHash: keccak256("in"),
            reportHash: reportHash,
            periodStart: pStart,
            periodEnd: pEnd,
            predictedRequestsScaled: 500,
            shouldCache: true,
            reportURI: uri
        });
    }

    function testFuzz_CacheAuditRegistry_RejectsInvalidDuplicateAndUnauthorized(
        address callerRaw,
        bytes32 reportHash,
        uint64 badStart,
        uint16 overUriLenRaw
    ) public {
        vm.assume(reportHash != bytes32(0));
        address caller = _validActor(callerRaw);
        if (caller == ORACLE) {
            caller = address(0x4401);
        }

        // Unauthorized caller rejected
        vm.expectRevert(
            abi.encodeWithSelector(
                IAccessControl.AccessControlUnauthorizedAccount.selector,
                caller,
                audit.ORACLE_ROLE()
            )
        );
        vm.prank(caller);
        audit.publishAudit(_sampleAudit(reportHash, 100, 200, "ipfs://valid"));

        // Invalid period (periodEnd <= periodStart) rejected
        uint64 s = uint64(bound(uint256(badStart), 1, type(uint64).max));
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(_sampleAudit(reportHash, s, s, "ipfs://valid"));

        // Over-length URI (> 256) rejected
        uint256 badLen = bound(uint256(overUriLenRaw), audit.MAX_REPORT_URI_LENGTH() + 1, 400);
        vm.expectRevert(CacheAuditRegistry.InvalidReport.selector);
        vm.prank(ORACLE);
        audit.publishAudit(_sampleAudit(reportHash, 100, 200, _asciiString(badLen, "z")));

        // Publish valid, then confirm DuplicateReport on identical reportHash
        vm.prank(ORACLE);
        audit.publishAudit(_sampleAudit(reportHash, 100, 200, "ipfs://valid"));

        vm.expectRevert(abi.encodeWithSelector(CacheAuditRegistry.DuplicateReport.selector, reportHash));
        vm.prank(ORACLE);
        audit.publishAudit(_sampleAudit(reportHash, 100, 200, "ipfs://valid"));
    }
}
